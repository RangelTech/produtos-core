"""Funil de entrega rápida (spec 106): quiz → dados → prévia → checkout transparente → entrega na hora → bump no WhatsApp.

Cada produto registra o funil com as portas (quizzes em JSON), as ofertas da Cakto e duas funções:
  previa(lead) -> dict          o pedaço do resultado mostrado antes de pagar (o resto vai borrado)
  gerar(lead, itens) -> list    lista de (nome_arquivo, bytes, tipo) entregue depois do Pix/cartão aprovado
e opcionalmente ativar_bump(lead, item) para ligar o acompanhamento no WhatsApp.

Rotas: GET /q/{porta} (página), GET /api/funil/quiz/{porta}, POST /api/funil/lead, POST /api/funil/pagar,
GET /api/funil/status/{pedido}, POST /api/funil/cakto (webhook), GET /e/{token}/{arquivo} (download).
O cartão é tokenizado no navegador pelo SDK da Cakto: número e CVV nunca passam por aqui.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Callable

import httpx

try:  # FastAPI só é preciso para registrar as rotas (os produtos já têm)
    from fastapi import Request
except ImportError:  # pragma: no cover
    Request = None

log = logging.getLogger("funil")
API = "https://api.cakto.com.br"
UA = "curl/8.5.0"  # o Cloudflare da Cakto barra o User-Agent padrão do Python (erro 1010)
PAGO = ("paid", "authorized")
RECUSADO = ("refused", "declined", "canceled", "chargedback", "blocked", "acquirer_error")


class FunilErro(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


# ----------------------------------------------------------------------------------------------- Cakto
class Cakto:
    """API pública da Cakto com o token em cache (vale 10 h; pedir toda hora dá 429)."""

    def __init__(self, client_id: str, client_secret: str, transport: httpx.BaseTransport | None = None):
        self.cid, self.sec = client_id or "", client_secret or ""
        self.http = httpx.Client(timeout=40.0, transport=transport, headers={"User-Agent": UA})
        self._tok: tuple[str, float] | None = None
        self._trava = threading.Lock()

    @property
    def ligado(self) -> bool:
        return bool(self.cid and self.sec)

    def _token(self) -> str:
        with self._trava:
            if self._tok and self._tok[1] > time.time() + 60:
                return self._tok[0]
            r = self.http.post(API + "/public_api/token/", data={"client_id": self.cid, "client_secret": self.sec})
            if r.status_code != 200:
                raise FunilErro("O pagamento está indisponível agora. Tenta de novo em instantes.", 503)
            j = r.json()
            self._tok = (j["access_token"], time.time() + int(j.get("expires_in", 3600)))
            return self._tok[0]

    def criar(self, corpo: dict) -> dict:
        r = self.http.post(API + "/public_api/payments/", json=corpo, headers={
            "Authorization": "Bearer " + self._token(), "X-Idempotency-Key": str(uuid.uuid4())})
        if r.status_code >= 500:
            raise FunilErro("O pagamento está indisponível agora. Tenta de novo em instantes.", 503)
        j = r.json() if r.content else {}
        if r.status_code >= 300:
            log.warning("cakto recusou: %s", str(j)[:300])
            raise FunilErro(_erro_legivel(j), 422)
        return j

    def pedido(self, pedido_id: str) -> dict:
        r = self.http.get(API + f"/public_api/orders/{pedido_id}/", headers={"Authorization": "Bearer " + self._token()})
        if r.status_code >= 300:
            raise FunilErro("Não consegui consultar o pagamento agora.", 503)
        return r.json()


def _erro_legivel(j) -> str:
    t = str(j)
    if "docNumber" in t or "cpf" in t.lower():
        return "Confere o CPF: ele precisa ser válido."
    if "phone" in t:
        return "Confere o WhatsApp com DDD."
    if "email" in t:
        return "Confere o e-mail."
    if "card" in t or "token" in t:
        return "Não deu para usar esse cartão. Confere os dados ou tenta outro."
    return "Não deu para concluir o pagamento. Confere os dados e tenta de novo."


def so_digitos(v) -> str:
    return re.sub(r"\D", "", str(v or ""))


def cpf_valido(cpf) -> bool:
    c = so_digitos(cpf)
    if len(c) != 11 or c == c[0] * 11:
        return False
    for n in (9, 10):
        s = sum(int(c[i]) * (n + 1 - i) for i in range(n))
        if int(c[n]) != (s * 10 % 11) % 10:
            return False
    return True


def telefone_e164(tel) -> str:
    d = so_digitos(tel)
    if len(d) in (10, 11):
        d = "55" + d
    if not (12 <= len(d) <= 13 and d.startswith("55")):
        raise FunilErro("Confere o WhatsApp com DDD.")
    return d


def qr_svg(texto: str) -> str:
    """QR do Pix em SVG com viewBox (sem viewBox o CSS corta e o banco não lê: armadilha do Viralizaí 02/12)."""
    try:
        import segno
        return segno.make(texto, error="m").svg_inline(scale=4, border=2, omitsize=True)
    except Exception:  # segno é opcional; sem ele a página mostra só o copia-e-cola
        return ""


# ----------------------------------------------------------------------------------------------- banco
ESQUEMA = """
CREATE TABLE IF NOT EXISTS funil_leads (id TEXT PRIMARY KEY, porta TEXT, respostas TEXT, dados TEXT, previa TEXT,
  origem TEXT, criado REAL);
CREATE TABLE IF NOT EXISTS funil_pedidos (id TEXT PRIMARY KEY, lead TEXT, itens TEXT, valor REAL, metodo TEXT, status TEXT,
  copia_e_cola TEXT, criado REAL, pago_em REAL, entregue_em REAL, token TEXT, arquivos TEXT, erro TEXT);
CREATE INDEX IF NOT EXISTS funil_pedidos_lead ON funil_pedidos(lead);
"""


class Banco:
    def __init__(self, caminho: str):
        Path(caminho).parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(caminho, check_same_thread=False, isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript(ESQUEMA)
        self.t = threading.Lock()

    def um(self, sql, *p):
        with self.t:
            r = self.c.execute(sql, p).fetchone()
        return dict(r) if r else None

    def ex(self, sql, *p):
        with self.t:
            self.c.execute(sql, p)

    def todos(self, sql, *p) -> list[dict]:
        with self.t:
            return [dict(r) for r in self.c.execute(sql, p).fetchall()]


# ----------------------------------------------------------------------------------------------- funil
@dataclass
class Oferta:
    codigo: str          # "principal", "bump1", "zap"
    nome: str
    preco: float
    oferta_cakto: str    # id curto da oferta (pay.cakto.com.br/<id>)
    descricao: str = ""
    de: float = 0.0      # preço "de" riscado (opcional)
    recorrente: bool = False
    preco_usd: float = 0.0   # fora do Brasil: cartão em dólar (Pix só existe em BRL)
    oferta_usd: str = ""     # oferta da Cakto no produto-irmão em USD


IDIOMAS = ("pt", "en", "es", "fr")
MSG = {  # mensagens do servidor que o cliente vê, por idioma
    "Confere o e-mail.": {"en": "Check your e-mail.", "es": "Revisa tu correo.", "fr": "Vérifiez votre e-mail."},
    "Escreve o nome completo.": {"en": "Type your full name.", "es": "Escribe tu nombre completo.", "fr": "Indiquez votre nom complet."},
    "Confere o WhatsApp com DDD.": {"en": "Check your WhatsApp number with country code.", "es": "Revisa tu WhatsApp con código de país.",
                                    "fr": "Vérifiez votre WhatsApp avec l'indicatif du pays."},
    "Recarrega a página e tenta de novo.": {"en": "Reload the page and try again.", "es": "Recarga la página e inténtalo de nuevo.",
                                            "fr": "Rechargez la page et réessayez."},
    "Essa combinação não está disponível. Desmarca um dos adicionais e tenta de novo.": {
        "en": "This combination is not available. Uncheck one add-on and try again.",
        "es": "Esta combinación no está disponible. Desmarca un adicional e inténtalo de nuevo.",
        "fr": "Cette combinaison n'est pas disponible. Décochez un supplément et réessayez."},
    "Não deu para validar o cartão. Confere os dados e tenta de novo.": {
        "en": "We couldn't validate the card. Check the details and try again.",
        "es": "No pudimos validar la tarjeta. Revisa los datos e inténtalo de nuevo.",
        "fr": "Impossible de valider la carte. Vérifiez les informations et réessayez."},
    "O pagamento está indisponível agora. Tenta de novo em instantes.": {
        "en": "Payment is unavailable right now. Try again in a moment.", "es": "El pago no está disponible ahora. Inténtalo en un momento.",
        "fr": "Le paiement est indisponible. Réessayez dans un instant."},
    "Não deu para concluir o pagamento. Tenta de novo.": {"en": "We couldn't complete the payment. Try again.",
                                                          "es": "No pudimos completar el pago. Inténtalo de nuevo.",
                                                          "fr": "Impossible de finaliser le paiement. Réessayez."},
    "Sessão expirada. Refaz o teste, leva 1 minuto.": {"en": "Session expired. Take the quiz again, it takes 1 minute.",
                                                       "es": "La sesión expiró. Haz el test de nuevo, toma 1 minuto.",
                                                       "fr": "Session expirée. Refaites le test, cela prend 1 minute."},
    "Confere os dados e tenta de novo.": {"en": "Check your answers and try again.", "es": "Revisa tus datos e inténtalo de nuevo.",
                                          "fr": "Vérifiez vos réponses et réessayez."},
    "Fora do Brasil o pagamento é só no cartão.": {"en": "Outside Brazil, payment is by card only.",
                                                   "es": "Fuera de Brasil, el pago es solo con tarjeta.",
                                                   "fr": "Hors du Brésil, le paiement se fait uniquement par carte."},
}
EMAIL = {
    "pt": ("{marca}: seu material está pronto", "Oi, {nome}! Aqui está o que você comprou:", "O link é seu: guarde este e-mail."),
    "en": ("{marca}: your material is ready", "Hi, {nome}! Here is what you bought:", "This link is yours: keep this e-mail."),
    "es": ("{marca}: tu material está listo", "¡Hola, {nome}! Aquí está lo que compraste:", "El enlace es tuyo: guarda este correo."),
    "fr": ("{marca} : votre contenu est prêt", "Bonjour {nome} ! Voici ce que vous avez acheté :", "Ce lien est à vous : gardez cet e-mail."),
}


def idioma(lang) -> str:
    l = str(lang or "").lower()[:2]
    return l if l in IDIOMAS else "pt"


def traduz(msg: str, lang: str) -> str:
    return (MSG.get(msg) or {}).get(lang, msg)


def telefone_intl(tel) -> str:
    """Telefone fora do Brasil: só dígitos com o código do país (E.164 sem o +)."""
    d = so_digitos(tel)
    if not 8 <= len(d) <= 15:
        raise FunilErro("Confere o WhatsApp com DDD.")
    return d


@dataclass
class Funil:
    produto: str                         # "astral", "devocional"...
    marca: str                           # nome que aparece na página e no e-mail
    pasta_quizzes: str                   # pasta com <porta>.json
    pasta_dados: str                     # onde ficam banco e entregas
    ofertas: dict[str, dict[str, Oferta]]  # porta -> {codigo -> Oferta}
    previa: Callable[[dict], dict]
    gerar: Callable[[dict, list[str]], list[tuple[str, bytes, str]]]
    cakto: Cakto
    base_url: str
    enviar_email: Callable[[str, str, str], None] | None = None
    ativar_bump: Callable[[dict, str], None] | None = None
    webhook_segredo: str = ""
    sdk_client_id: str = ""
    pixel_id: str = ""
    # API de Conversões da Meta: a compra também sai do servidor (mesmo event_id do navegador, a Meta junta os dois).
    # Vazio = lê META_CAPI_TOKEN do ambiente; sem token ou sem pixel não manda nada.
    capi_token: str = ""
    tema: dict = field(default_factory=dict)
    whatsapp_suporte: str = ""
    # A API da Cakto aceita 1 item por cobrança: produto + adicionais viram uma oferta-combo cadastrada na Cakto.
    # porta -> {"ano2027+zap": "<oferta>"}; a chave é a lista de adicionais em ordem alfabética, unida por "+".
    combos: dict[str, dict[str, str]] = field(default_factory=dict)
    combos_usd: dict[str, dict[str, str]] = field(default_factory=dict)  # mesmas chaves, ofertas do produto em USD
    # Botões extras na entrega (ex.: link do WhatsApp da IA): lead -> [(texto, url)]
    links_entrega: Callable[[dict], list] | None = None
    # Webhook da Cakto que não é de pedido do funil (ex.: renovação mensal da IA): corpo -> tratou?
    webhook_extra: Callable[[dict], bool] | None = None

    def __post_init__(self):
        self.db = Banco(str(Path(self.pasta_dados) / "funil.db"))
        self.dir_entregas = Path(self.pasta_dados) / "entregas"
        self.dir_entregas.mkdir(parents=True, exist_ok=True)
        self._entregando: set[str] = set()
        self._trava = threading.Lock()
        self._capi_feitos: set[str] = set()
        if not self.capi_token:
            self.capi_token = os.environ.get("META_CAPI_TOKEN", "")

    # --------------------------------------------------------------- quiz
    def moeda(self, porta: str, lang: str, moeda: str = "") -> str:
        """BRL (Pix e cartão) no Brasil; USD (só cartão) fora, se a porta tiver ofertas em dólar."""
        ofs = self.ofertas.get(porta, {})
        tem_usd = bool(ofs) and all(o.oferta_usd for o in ofs.values())
        quer = (moeda or "").upper() or ("BRL" if lang == "pt" else "USD")
        return "USD" if quer == "USD" and tem_usd else "BRL"

    def quiz(self, porta: str, lang: str = "pt", moeda: str = "") -> dict:
        if not re.fullmatch(r"[a-z0-9-]{2,40}", porta or ""):
            raise FunilErro("Página não encontrada.", 404)
        lang = idioma(lang)
        p = Path(self.pasta_quizzes) / lang / f"{porta}.json"
        if lang == "pt" or not p.exists():  # sem tradução dessa porta: abre em português
            p, lang = Path(self.pasta_quizzes) / f"{porta}.json", "pt"
        if not p.exists():
            raise FunilErro("Página não encontrada.", 404)
        q = json.loads(p.read_text(encoding="utf-8"))
        q["lang"] = lang
        q["idiomas"] = ["pt"] + [l for l in IDIOMAS[1:] if (Path(self.pasta_quizzes) / l / f"{porta}.json").exists()]
        q["moeda"] = self.moeda(porta, lang, moeda)
        q["porta"] = porta
        q["marca"] = self.marca
        q["tema"] = {**self.tema, **(q.get("tema") or {})}
        usd = q["moeda"] == "USD"
        q["ofertas"] = [{k: v for k, v in vars(o).items() if k not in ("oferta_cakto", "oferta_usd", "preco_usd")}
                        | {"oferta_cakto": None, "preco": o.preco_usd if usd else o.preco} for o in self.ofertas.get(porta, {}).values()]
        q["sdk_client_id"] = self.sdk_client_id
        q["pixel_id"] = self.pixel_id
        q["pagamento_ativo"] = self.cakto.ligado
        return q

    def criar_lead(self, porta: str, respostas: dict, dados: dict, origem: str = "", lang: str = "pt", moeda: str = "",
                   meta: dict | None = None) -> dict:
        q = self.quiz(porta, lang, moeda)  # valida a porta
        if not isinstance(respostas, dict) or not isinstance(dados, dict):
            raise FunilErro("Respostas inválidas.")
        dados = {k: str(v)[:200] for k, v in dados.items() if not str(k).startswith("_")}
        dados["_lang"], dados["_moeda"] = q["lang"], q["moeda"]
        for k in ("fbp", "fbc"):  # cookies do Pixel: ligam a compra do servidor ao clique no anúncio
            v = str((meta or {}).get(k) or "")[:200]
            if re.fullmatch(r"fb\.\d\.\d+\.[\w.-]+", v):
                dados["_" + k] = v
        respostas = {str(k)[:60]: (v if isinstance(v, (list, int, float)) else str(v)[:300]) for k, v in respostas.items()}
        lid = secrets.token_urlsafe(12)
        lead = {"id": lid, "porta": porta, "respostas": respostas, "dados": dados, "lang": q["lang"]}
        try:
            prev = self.previa(lead)
        except FunilErro:
            raise
        except Exception as e:  # dado estranho não pode derrubar a página
            log.exception("previa falhou: %s", e)
            raise FunilErro(traduz("Confere os dados e tenta de novo.", q["lang"]))
        self.db.ex("INSERT INTO funil_leads VALUES (?,?,?,?,?,?,?)", lid, porta, json.dumps(respostas, ensure_ascii=False),
                   json.dumps(dados, ensure_ascii=False), json.dumps(prev, ensure_ascii=False), origem[:200], time.time())
        return {"lead": lid, "previa": prev}

    def lead(self, lid: str) -> dict:
        r = self.db.um("SELECT * FROM funil_leads WHERE id=?", lid)
        if not r:
            raise FunilErro("Sessão expirada. Refaz o teste, leva 1 minuto.", 404)
        dados = json.loads(r["dados"])
        return {"id": r["id"], "porta": r["porta"], "respostas": json.loads(r["respostas"]), "dados": dados,
                "previa": json.loads(r["previa"] or "{}"), "lang": idioma(dados.get("_lang")), "moeda": dados.get("_moeda") or "BRL"}

    # --------------------------------------------------------------- pagamento
    def pagar(self, lid: str, itens: list[str], metodo: str, cliente: dict, fingerprint: str, ip: str = "",
              card_token: str = "", antifraude: str = "", ua: str = "") -> dict:
        lead = self.lead(lid)
        if ip or ua:  # vão junto na compra da API de Conversões
            lead["dados"].update({k: v for k, v in (("_ip", ip[:60]), ("_ua", ua[:400])) if v})
        try:
            return self._pagar(lead, itens, metodo, cliente, fingerprint, ip, card_token, antifraude)
        except FunilErro as e:
            raise FunilErro(traduz(str(e), lead["lang"]), e.status)

    def _pagar(self, lead: dict, itens: list[str], metodo: str, cliente: dict, fingerprint: str, ip: str,
               card_token: str, antifraude: str) -> dict:
        lid, usd = lead["id"], lead["moeda"] == "USD"
        catalogo = self.ofertas.get(lead["porta"], {})
        if "principal" not in catalogo:
            raise FunilErro("Produto indisponível.", 404)
        itens = ["principal"] + [i for i in dict.fromkeys(itens or []) if i in catalogo and i != "principal"]
        if metodo not in ("pix", "credit_card"):
            raise FunilErro("Escolhe Pix ou cartão.")
        if usd and metodo != "credit_card":
            raise FunilErro("Fora do Brasil o pagamento é só no cartão.")
        nome = str(cliente.get("nome") or lead["dados"].get("nome") or "").strip()[:120]
        email = str(cliente.get("email") or lead["dados"].get("email") or "").strip().lower()[:160]
        if len(nome.split()) < 2:
            raise FunilErro("Escreve o nome completo.")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise FunilErro("Confere o e-mail.")
        if not usd and not cpf_valido(cliente.get("cpf")):
            raise FunilErro("Confere o CPF: ele precisa ser válido.")
        if not re.fullmatch(r"[\w-]{8,120}", fingerprint or ""):
            raise FunilErro("Recarrega a página e tenta de novo.")
        tel = (telefone_intl if usd else telefone_e164)(cliente.get("whatsapp") or lead["dados"].get("whatsapp"))
        extras = "+".join(sorted(itens[1:]))
        if usd:
            oferta = catalogo["principal"].oferta_usd if not extras else (self.combos_usd.get(lead["porta"]) or {}).get(extras)
        else:
            oferta = catalogo["principal"].oferta_cakto if not extras else (self.combos.get(lead["porta"]) or {}).get(extras)
        if not oferta:
            raise FunilErro("Essa combinação não está disponível. Desmarca um dos adicionais e tenta de novo.")
        corpo = {"paymentMethod": metodo, "items": [{"offerId": oferta, "quantity": 1}],
                 "customer": {"name": nome, "email": email, "phone": tel, "fingerprint": fingerprint, **({"ip": ip} if ip else {}),
                              **({} if usd else {"docType": "cpf", "docNumber": so_digitos(cliente.get("cpf"))})}}
        if metodo == "credit_card":
            if not card_token or not antifraude:
                raise FunilErro("Não deu para validar o cartão. Confere os dados e tenta de novo.")
            corpo["card"] = {"token": card_token}
            corpo["antifraud_profiling_attempt_reference"] = antifraude
            corpo["installments"] = 1
        else:
            corpo["pixExpiresIn"] = 30 * 60
        if not self.cakto.ligado:
            raise FunilErro("O pagamento está indisponível agora. Tenta de novo em instantes.", 503)
        p = self.cakto.criar(corpo)
        pid = str(p.get("id") or "")
        if not pid:
            raise FunilErro("Não deu para concluir o pagamento. Tenta de novo.", 502)
        try:  # a Cakto pode somar taxa ao Pix: vale o que ela cobrou
            valor = round(float(p.get("amount")), 2)
        except (TypeError, ValueError):
            valor = round(sum((catalogo[i].preco_usd if usd else catalogo[i].preco) for i in itens), 2)
        pix = (p.get("pix") or {}).get("qrCode") or ""
        dados = dict(lead["dados"], nome=nome, email=email, whatsapp=tel)
        self.db.ex("UPDATE funil_leads SET dados=? WHERE id=?", json.dumps(dados, ensure_ascii=False), lid)
        self.db.ex("INSERT OR REPLACE INTO funil_pedidos (id,lead,itens,valor,metodo,status,copia_e_cola,criado) VALUES (?,?,?,?,?,?,?,?)",
                   pid, lid, json.dumps(itens), valor, metodo, p.get("status") or "waiting_payment", pix, time.time())
        if (p.get("status") or "") in PAGO:
            self.confirmar(pid)
        return {"id": pid, "status": p.get("status"), "valor": valor,
                "pix": {"copia_e_cola": pix, "qr_svg": qr_svg(pix)} if pix else None}

    def status(self, pid: str) -> dict:
        r = self.db.um("SELECT * FROM funil_pedidos WHERE id=?", pid)
        if not r:
            raise FunilErro("Pagamento não encontrado.", 404)
        if r["status"] not in PAGO and r["status"] not in RECUSADO and time.time() - (r["criado"] or 0) < 3600:
            try:
                st = (self.cakto.pedido(pid).get("status") or "")
                if st and st != r["status"]:
                    self.db.ex("UPDATE funil_pedidos SET status=? WHERE id=?", st, pid)
                if st in PAGO:
                    self.confirmar(pid)
                r = self.db.um("SELECT * FROM funil_pedidos WHERE id=?", pid)
            except FunilErro:
                pass
        pago = r["status"] in PAGO
        arquivos = json.loads(r["arquivos"] or "[]")
        extras = []
        if pago and r["entregue_em"] and self.links_entrega:
            try:
                extras = [{"t": t, "u": u} for t, u in (self.links_entrega(self.lead(r["lead"])) or [])]
            except Exception as e:  # noqa: BLE001
                log.warning("links extras: %s", e)
        return {"pago": pago, "recusado": r["status"] in RECUSADO, "entregue": bool(r["entregue_em"]), "extras": extras,
                "arquivos": [f"/e/{r['token']}/{a}" for a in arquivos] if pago and r["token"] else [],
                "erro": bool(r["erro"]) and not r["entregue_em"]}

    # --------------------------------------------------------------- entrega
    def confirmar(self, pid: str) -> None:
        r = self.db.um("SELECT * FROM funil_pedidos WHERE id=?", pid)
        if not r:
            return
        if r["status"] not in PAGO:
            self.db.ex("UPDATE funil_pedidos SET status='paid', pago_em=? WHERE id=?", time.time(), pid)
        elif not r["pago_em"]:
            self.db.ex("UPDATE funil_pedidos SET pago_em=? WHERE id=?", time.time(), pid)
        if not r["pago_em"] and self.pixel_id and self.capi_token:
            with self._trava:
                novo = pid not in self._capi_feitos
                self._capi_feitos.add(pid)
            if novo:
                threading.Thread(target=self._capi_compra, args=(pid,), daemon=True).start()
        with self._trava:
            if r["entregue_em"] or pid in self._entregando:
                return
            self._entregando.add(pid)
        threading.Thread(target=self._entregar, args=(pid,), daemon=True).start()

    def _entregar(self, pid: str) -> None:
        try:
            r = self.db.um("SELECT * FROM funil_pedidos WHERE id=?", pid)
            lead = self.lead(r["lead"])
            itens = json.loads(r["itens"])
            arquivos = self.gerar(lead, itens)
            token = r["token"] or secrets.token_urlsafe(18)
            pasta = self.dir_entregas / token
            pasta.mkdir(parents=True, exist_ok=True)
            nomes = []
            for nome, conteudo, _tipo in arquivos:
                nome = re.sub(r"[^\w.-]", "_", nome)[:80]
                (pasta / nome).write_bytes(conteudo)
                nomes.append(nome)
            self.db.ex("UPDATE funil_pedidos SET token=?, arquivos=?, entregue_em=?, erro=NULL WHERE id=?",
                       token, json.dumps(nomes), time.time(), pid)
            if self.ativar_bump:  # antes do e-mail: o bump de IA gera o link do WhatsApp que vai junto
                for i in itens:
                    if i != "principal":
                        try:
                            self.ativar_bump(lead, i)
                        except Exception as e:
                            log.warning("ativar bump %s falhou (%s): %s", i, pid, e)
            if self.enviar_email and lead["dados"].get("email"):
                links = "".join(f'<p><a href="{self.base_url}/e/{token}/{n}">{n}</a></p>' for n in nomes)
                for t, u in ((self.links_entrega(lead) or []) if self.links_entrega else []):
                    links += f'<p><a href="{u}"><b>{t}</b></a></p>'

                assunto, oi, fim = EMAIL[lead["lang"]]
                primeiro = (lead["dados"].get("nome") or "").split(" ")[0]
                try:
                    self.enviar_email(lead["dados"]["email"], assunto.format(marca=self.marca),
                                      f"<p>{oi.format(nome=primeiro)}</p>{links}<p>{fim}</p>")
                except Exception as e:
                    log.warning("e-mail de entrega falhou (%s): %s", pid, e)
        except Exception as e:
            log.exception("entrega falhou %s", pid)
            self.db.ex("UPDATE funil_pedidos SET erro=? WHERE id=?", str(e)[:300], pid)
        finally:
            with self._trava:
                self._entregando.discard(pid)

    def capi_evento(self, pid: str) -> dict:
        """Evento Purchase da API de Conversões (dado pessoal só em SHA-256, como a Meta pede)."""
        r = self.db.um("SELECT * FROM funil_pedidos WHERE id=?", pid)
        lead = self.lead(r["lead"])
        d = lead["dados"]
        h = lambda v: hashlib.sha256(v.strip().lower().encode()).hexdigest()  # noqa: E731
        nome = (d.get("nome") or "").split()
        ud = {"external_id": [h(lead["id"])]}
        if d.get("email"):
            ud["em"] = [h(d["email"])]
        if so_digitos(d.get("whatsapp")):
            ud["ph"] = [h(so_digitos(d["whatsapp"]))]
        if nome:
            ud["fn"] = [h(nome[0])]
        if len(nome) > 1:
            ud["ln"] = [h(nome[-1])]
        if lead["moeda"] == "BRL":
            ud["country"] = [h("br")]
        for k, c in (("_ip", "client_ip_address"), ("_ua", "client_user_agent"), ("_fbp", "fbp"), ("_fbc", "fbc")):
            if d.get(k):
                ud[c] = d[k]
        return {"event_name": "Purchase", "event_time": int(r["pago_em"] or time.time()), "event_id": pid,
                "action_source": "website", "event_source_url": f"{self.base_url}/q/{lead['porta']}", "user_data": ud,
                "custom_data": {"value": float(r["valor"] or 0), "currency": lead["moeda"], "content_name": lead["porta"],
                                "content_ids": json.loads(r["itens"] or "[]"), "content_type": "product", "order_id": pid}}

    def _capi_compra(self, pid: str) -> None:
        try:
            corpo = {"data": [self.capi_evento(pid)]}
            if os.environ.get("META_CAPI_TESTE"):  # código de teste do Gerenciador de Eventos
                corpo["test_event_code"] = os.environ["META_CAPI_TESTE"]
            resp = httpx.post(f"https://graph.facebook.com/v21.0/{self.pixel_id}/events",
                              params={"access_token": self.capi_token}, json=corpo, timeout=20)
            if resp.status_code >= 400:
                log.warning("CAPI compra %s: HTTP %s %s", pid, resp.status_code, resp.text[:300])
        except Exception as e:  # nunca atrapalha a entrega
            log.warning("CAPI compra %s falhou: %s", pid, e)

    def arquivo(self, token: str, nome: str) -> Path:
        if not re.fullmatch(r"[\w-]{10,40}", token or "") or not re.fullmatch(r"[\w.-]{1,80}", nome or ""):
            raise FunilErro("Arquivo não encontrado.", 404)
        p = self.dir_entregas / token / nome
        if not p.is_file():
            raise FunilErro("Arquivo não encontrado.", 404)
        return p

    def webhook(self, corpo: dict) -> str:
        if self.webhook_segredo and corpo.get("secret") != self.webhook_segredo:
            raise FunilErro("segredo inválido", 401)
        ev = corpo.get("event") or ""
        data = corpo.get("data") or {}
        if isinstance(data, list):
            data = data[0] if data else {}
        pid = str(data.get("id") or "")
        if not pid or not self.db.um("SELECT id FROM funil_pedidos WHERE id=?", pid):
            if self.webhook_extra and self.webhook_extra(corpo):
                return "ok"
            return "ignorado"
        if ev == "purchase_approved":
            self.confirmar(pid)
            return "ok"
        if ev in ("refund", "chargeback", "purchase_refused"):
            self.db.ex("UPDATE funil_pedidos SET status=? WHERE id=?", ev, pid)
            return "ok"
        return "ignorado"


# ----------------------------------------------------------------------------------------------- rotas
def _estatico(nome: str) -> str:
    return resources.files("produtos_core").joinpath("static/funil/" + nome).read_text(encoding="utf-8")


def registrar(app, f: Funil) -> Funil:
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

    def erro(e: FunilErro):
        return JSONResponse({"detail": str(e)}, status_code=e.status)

    pagina = _estatico("quiz.html")

    def _pag(porta: str, lang: str):
        try:
            q = f.quiz(porta, lang)
        except FunilErro as e:
            return HTMLResponse("<h1>404</h1>", status_code=e.status)
        titulo = str(q.get("titulo_pagina") or q.get("titulo") or f.marca).replace("<", "")
        return HTMLResponse(pagina.replace("{{TITULO}}", titulo).replace("{{PORTA}}", porta).replace("{{LANG}}", q["lang"])
                            .replace("{{DESCRICAO}}", str(q.get("descricao") or "").replace('"', "'").replace("<", "")))

    @app.get("/q/{porta}", response_class=HTMLResponse)
    def funil_pagina(porta: str, request: Request):
        lang = request.query_params.get("lang") or ""
        if not lang:  # sem ?lang, usa o idioma do navegador
            lang = (request.headers.get("accept-language") or "pt")[:2]
        return _pag(porta, lang)

    @app.get("/{lang}/q/{porta}", response_class=HTMLResponse)
    def funil_pagina_lang(lang: str, porta: str):
        if lang not in IDIOMAS:
            return HTMLResponse("<h1>404</h1>", status_code=404)
        return _pag(porta, lang)

    @app.get("/q/_/quiz.js")
    def funil_js():
        return Response(_estatico("quiz.js"), media_type="application/javascript", headers={"Cache-Control": "max-age=300"})

    @app.get("/q/_/quiz.css")
    def funil_css():
        return Response(_estatico("quiz.css"), media_type="text/css", headers={"Cache-Control": "max-age=300"})

    @app.get("/api/funil/quiz/{porta}")
    def funil_quiz(porta: str, lang: str = "pt", moeda: str = ""):
        try:
            return f.quiz(porta, lang, moeda)
        except FunilErro as e:
            return erro(e)

    @app.post("/api/funil/lead")
    async def funil_lead(request: Request):
        try:
            b = await request.json()
            return f.criar_lead(str(b.get("porta") or ""), b.get("respostas") or {}, b.get("dados") or {},
                                str(b.get("origem") or request.headers.get("referer") or ""), str(b.get("lang") or "pt"),
                                str(b.get("moeda") or ""), b.get("meta") if isinstance(b.get("meta"), dict) else None)
        except FunilErro as e:
            return erro(e)
        except ValueError:
            return erro(FunilErro("Pedido inválido."))

    @app.post("/api/funil/pagar")
    async def funil_pagar(request: Request):
        from starlette.concurrency import run_in_threadpool
        try:
            b = await request.json()
            ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
            return await run_in_threadpool(f.pagar, str(b.get("lead") or ""), b.get("itens") or [], str(b.get("metodo") or ""),
                                           b.get("cliente") or {}, str(b.get("fingerprint") or ""), ip,
                                           str(b.get("card_token") or ""), str(b.get("antifraude") or ""),
                                           request.headers.get("user-agent") or "")
        except FunilErro as e:
            return erro(e)
        except ValueError:
            return erro(FunilErro("Pedido inválido."))

    @app.get("/api/funil/status/{pid}")
    def funil_status(pid: str):
        try:
            return f.status(pid)
        except FunilErro as e:
            return erro(e)

    @app.post("/api/funil/cakto")
    async def funil_webhook(request: Request):
        try:
            return {"ok": f.webhook(await request.json())}
        except FunilErro as e:
            return erro(e)
        except ValueError:
            return erro(FunilErro("corpo inválido"))

    @app.get("/e/{token}/{nome}")
    def funil_arquivo(token: str, nome: str):
        try:
            p = f.arquivo(token, nome)
        except FunilErro as e:
            return HTMLResponse("<h1>Arquivo não encontrado</h1>", status_code=e.status)
        return FileResponse(p, filename=p.name)

    app.state.funil = f
    return f
