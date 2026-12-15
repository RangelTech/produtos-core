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

import json
import logging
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
    tema: dict = field(default_factory=dict)
    whatsapp_suporte: str = ""
    # A API da Cakto aceita 1 item por cobrança: produto + adicionais viram uma oferta-combo cadastrada na Cakto.
    # porta -> {"ano2027+zap": "<oferta>"}; a chave é a lista de adicionais em ordem alfabética, unida por "+".
    combos: dict[str, dict[str, str]] = field(default_factory=dict)

    def __post_init__(self):
        self.db = Banco(str(Path(self.pasta_dados) / "funil.db"))
        self.dir_entregas = Path(self.pasta_dados) / "entregas"
        self.dir_entregas.mkdir(parents=True, exist_ok=True)
        self._entregando: set[str] = set()
        self._trava = threading.Lock()

    # --------------------------------------------------------------- quiz
    def quiz(self, porta: str) -> dict:
        if not re.fullmatch(r"[a-z0-9-]{2,40}", porta or ""):
            raise FunilErro("Página não encontrada.", 404)
        p = Path(self.pasta_quizzes) / f"{porta}.json"
        if not p.exists():
            raise FunilErro("Página não encontrada.", 404)
        q = json.loads(p.read_text(encoding="utf-8"))
        q["porta"] = porta
        q["marca"] = self.marca
        q["tema"] = {**self.tema, **(q.get("tema") or {})}
        q["ofertas"] = [vars(o) | {"oferta_cakto": None} for o in self.ofertas.get(porta, {}).values()]
        q["sdk_client_id"] = self.sdk_client_id
        q["pixel_id"] = self.pixel_id
        q["pagamento_ativo"] = self.cakto.ligado
        return q

    def criar_lead(self, porta: str, respostas: dict, dados: dict, origem: str = "") -> dict:
        self.quiz(porta)  # valida a porta
        if not isinstance(respostas, dict) or not isinstance(dados, dict):
            raise FunilErro("Respostas inválidas.")
        dados = {k: str(v)[:200] for k, v in dados.items()}
        respostas = {str(k)[:60]: (v if isinstance(v, (list, int, float)) else str(v)[:300]) for k, v in respostas.items()}
        lid = secrets.token_urlsafe(12)
        lead = {"id": lid, "porta": porta, "respostas": respostas, "dados": dados}
        try:
            prev = self.previa(lead)
        except FunilErro:
            raise
        except Exception as e:  # dado estranho não pode derrubar a página
            log.exception("previa falhou: %s", e)
            raise FunilErro("Confere os dados e tenta de novo.")
        self.db.ex("INSERT INTO funil_leads VALUES (?,?,?,?,?,?,?)", lid, porta, json.dumps(respostas, ensure_ascii=False),
                   json.dumps(dados, ensure_ascii=False), json.dumps(prev, ensure_ascii=False), origem[:200], time.time())
        return {"lead": lid, "previa": prev}

    def lead(self, lid: str) -> dict:
        r = self.db.um("SELECT * FROM funil_leads WHERE id=?", lid)
        if not r:
            raise FunilErro("Sessão expirada. Refaz o teste, leva 1 minuto.", 404)
        return {"id": r["id"], "porta": r["porta"], "respostas": json.loads(r["respostas"]), "dados": json.loads(r["dados"]),
                "previa": json.loads(r["previa"] or "{}")}

    # --------------------------------------------------------------- pagamento
    def pagar(self, lid: str, itens: list[str], metodo: str, cliente: dict, fingerprint: str, ip: str = "",
              card_token: str = "", antifraude: str = "") -> dict:
        lead = self.lead(lid)
        catalogo = self.ofertas.get(lead["porta"], {})
        if "principal" not in catalogo:
            raise FunilErro("Produto indisponível.", 404)
        itens = ["principal"] + [i for i in dict.fromkeys(itens or []) if i in catalogo and i != "principal"]
        if metodo not in ("pix", "credit_card"):
            raise FunilErro("Escolhe Pix ou cartão.")
        nome = str(cliente.get("nome") or lead["dados"].get("nome") or "").strip()[:120]
        email = str(cliente.get("email") or lead["dados"].get("email") or "").strip().lower()[:160]
        if len(nome.split()) < 2:
            raise FunilErro("Escreve o nome completo.")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise FunilErro("Confere o e-mail.")
        if not cpf_valido(cliente.get("cpf")):
            raise FunilErro("Confere o CPF: ele precisa ser válido.")
        if not re.fullmatch(r"[\w-]{8,120}", fingerprint or ""):
            raise FunilErro("Recarrega a página e tenta de novo.")
        tel = telefone_e164(cliente.get("whatsapp") or lead["dados"].get("whatsapp"))
        extras = "+".join(sorted(itens[1:]))
        oferta = catalogo["principal"].oferta_cakto if not extras else (self.combos.get(lead["porta"]) or {}).get(extras)
        if not oferta:
            raise FunilErro("Essa combinação não está disponível. Desmarca um dos adicionais e tenta de novo.")
        corpo = {"paymentMethod": metodo, "items": [{"offerId": oferta, "quantity": 1}],
                 "customer": {"name": nome, "email": email, "phone": tel, "fingerprint": fingerprint, "docType": "cpf",
                              "docNumber": so_digitos(cliente.get("cpf")), **({"ip": ip} if ip else {})}}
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
            valor = round(sum(catalogo[i].preco for i in itens), 2)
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
        return {"pago": pago, "recusado": r["status"] in RECUSADO, "entregue": bool(r["entregue_em"]),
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
            if self.enviar_email and lead["dados"].get("email"):
                links = "".join(f'<p><a href="{self.base_url}/e/{token}/{n}">{n}</a></p>' for n in nomes)
                try:
                    self.enviar_email(lead["dados"]["email"], f"{self.marca}: seu material está pronto",
                                      f"<p>Oi, {lead['dados'].get('nome', '').split(' ')[0]}! Aqui está o que você comprou:</p>{links}"
                                      f"<p>O link é seu: guarde este e-mail.</p>")
                except Exception as e:
                    log.warning("e-mail de entrega falhou (%s): %s", pid, e)
            if self.ativar_bump:
                for i in itens:
                    if i != "principal":
                        try:
                            self.ativar_bump(lead, i)
                        except Exception as e:
                            log.warning("ativar bump %s falhou (%s): %s", i, pid, e)
        except Exception as e:
            log.exception("entrega falhou %s", pid)
            self.db.ex("UPDATE funil_pedidos SET erro=? WHERE id=?", str(e)[:300], pid)
        finally:
            with self._trava:
                self._entregando.discard(pid)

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

    @app.get("/q/{porta}", response_class=HTMLResponse)
    def funil_pagina(porta: str):
        try:
            q = f.quiz(porta)
        except FunilErro as e:
            return HTMLResponse("<h1>Página não encontrada</h1>", status_code=e.status)
        titulo = str(q.get("titulo_pagina") or q.get("titulo") or f.marca).replace("<", "")
        return HTMLResponse(pagina.replace("{{TITULO}}", titulo).replace("{{PORTA}}", porta)
                            .replace("{{DESCRICAO}}", str(q.get("descricao") or "").replace('"', "'").replace("<", "")))

    @app.get("/q/_/quiz.js")
    def funil_js():
        return Response(_estatico("quiz.js"), media_type="application/javascript", headers={"Cache-Control": "max-age=300"})

    @app.get("/q/_/quiz.css")
    def funil_css():
        return Response(_estatico("quiz.css"), media_type="text/css", headers={"Cache-Control": "max-age=300"})

    @app.get("/api/funil/quiz/{porta}")
    def funil_quiz(porta: str):
        try:
            return f.quiz(porta)
        except FunilErro as e:
            return erro(e)

    @app.post("/api/funil/lead")
    async def funil_lead(request: Request):
        try:
            b = await request.json()
            return f.criar_lead(str(b.get("porta") or ""), b.get("respostas") or {}, b.get("dados") or {},
                                str(b.get("origem") or request.headers.get("referer") or ""))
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
                                           str(b.get("card_token") or ""), str(b.get("antifraude") or ""))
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
