"""IA no WhatsApp para o bump mensal do funil (spec 107 §2). Vale para todo produto que usa produtos_core.funil.

Como funciona:
- Só o Lucas conecta o chip (QR em /admin/ia-zap?chave=...). O cliente só usa o WhatsApp.
- Quem compra o bump recebe na entrega um link wa.me com um código (ZAP-123456). Mandou o código, o número fica vinculado.
- A IA responde com o prompt do produto + as respostas do quiz, no idioma do cliente, pelo Hermes dos produtos.
- O acesso vale 31 dias por pagamento. Renovação: oferta mensal da Cakto; o webhook dela estende o prazo. Três dias antes de
  vencer, a IA manda o link de renovação uma vez.
Gateway de canais: contrato `chatwoot-rt/docs/canais/CONTRATO_GATEWAY.md` (o mesmo da VolupIA e do Atende AI).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from typing import Callable

import httpx

try:  # FastAPI só é preciso para registrar as rotas
    from fastapi import BackgroundTasks, Request
except ImportError:  # pragma: no cover
    BackgroundTasks = Request = None

from .funil import Funil, FunilErro, idioma, qr_svg

log = logging.getLogger("ia_zap")
DIA = 86400
PADRAO = re.compile(r"ZAP[-\s]?(\d{6})", re.I)

ESQUEMA = """
CREATE TABLE IF NOT EXISTS ia_casa (id INTEGER PRIMARY KEY, conexao TEXT, estado TEXT, numero TEXT DEFAULT '', segredo TEXT, atualizado REAL);
CREATE TABLE IF NOT EXISTS ia_assinantes (lead TEXT PRIMARY KEY, email TEXT, whatsapp TEXT, lang TEXT, codigo_hash TEXT, conversa TEXT,
  desde REAL, ate REAL, avisado REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS ia_msgs (id INTEGER PRIMARY KEY AUTOINCREMENT, lead TEXT, papel TEXT, texto TEXT, quando REAL);
CREATE TABLE IF NOT EXISTS ia_eventos (id TEXT PRIMARY KEY, recebido REAL);
"""

TXT = {
    "pt": {"vinculado": "Pronto, {nome}! A partir de agora é só me chamar por aqui, a qualquer hora.",
           "sem_vinculo": "Oi! Para falar comigo, mande o código que veio no seu e-mail de compra (ZAP-000000).",
           "codigo_ruim": "Não achei esse código. Confere no seu e-mail de compra e manda de novo.",
           "vencido": "Seu acesso à IA venceu. Para continuar conversando: {link}",
           "aviso": "Seu acesso à IA vence em {dias} dias. Para não perder a conversa, renove aqui: {link}",
           "ocupado": "Tive um problema para responder agora. Manda de novo em um minuto?",
           "link": "Falar com a IA no WhatsApp"},
    "en": {"vinculado": "All set, {nome}! From now on, just message me here, anytime.",
           "sem_vinculo": "Hi! To talk to me, send the code from your purchase e-mail (ZAP-000000).",
           "codigo_ruim": "I couldn't find that code. Check your purchase e-mail and send it again.",
           "vencido": "Your AI access has expired. To keep talking: {link}",
           "aviso": "Your AI access expires in {dias} days. Renew here so you don't lose the chat: {link}",
           "ocupado": "I had a problem answering right now. Can you send it again in a minute?",
           "link": "Talk to the AI on WhatsApp"},
    "es": {"vinculado": "¡Listo, {nome}! Desde ahora, escríbeme por aquí cuando quieras.",
           "sem_vinculo": "¡Hola! Para hablar conmigo, envía el código de tu correo de compra (ZAP-000000).",
           "codigo_ruim": "No encontré ese código. Revisa tu correo de compra y envíalo de nuevo.",
           "vencido": "Tu acceso a la IA venció. Para seguir conversando: {link}",
           "aviso": "Tu acceso a la IA vence en {dias} días. Renueva aquí para no perder la conversación: {link}",
           "ocupado": "Tuve un problema para responder ahora. ¿Lo envías de nuevo en un minuto?",
           "link": "Hablar con la IA en WhatsApp"},
    "fr": {"vinculado": "C'est fait, {nome} ! Désormais, écrivez-moi ici quand vous voulez.",
           "sem_vinculo": "Bonjour ! Pour me parler, envoyez le code reçu dans votre e-mail d'achat (ZAP-000000).",
           "codigo_ruim": "Je ne trouve pas ce code. Vérifiez votre e-mail d'achat et renvoyez-le.",
           "vencido": "Votre accès à l'IA a expiré. Pour continuer : {link}",
           "aviso": "Votre accès à l'IA expire dans {dias} jours. Renouvelez ici pour garder la conversation : {link}",
           "ocupado": "J'ai eu un souci pour répondre. Vous pouvez renvoyer dans une minute ?",
           "link": "Parler à l'IA sur WhatsApp"},
}
LINGUA = {"pt": "português do Brasil", "en": "English", "es": "español", "fr": "français"}
REGRAS = ("Você conversa pelo WhatsApp: respostas curtas e diretas (até 6 linhas), sem markdown pesado, tom de amigo que entende "
          "do assunto. Responde tudo o que o cliente perguntar sobre o tema, sem recusa e sem sermão. Limites fixos: nada envolvendo "
          "menor de idade e nada que ajude a machucar alguém. Não indique remédio de tarja nem dose; indique natural, hábito e "
          "exercício. Responda sempre em {lingua}.")


def _h(x: str) -> str:
    return hashlib.sha256(x.encode()).hexdigest()


def assinatura_ok(segredo: str, ts: str, assinatura: str, corpo: bytes, tolerancia: int = 300) -> bool:
    try:
        t = int(ts)
    except (TypeError, ValueError):
        return False
    if abs(time.time() - t) > tolerancia:
        return False
    esperado = "sha256=" + hmac.new(segredo.encode(), f"{t}.".encode() + corpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, assinatura or "")


class Gateway:
    def __init__(self, url: str, token: str, conta: int, transport: httpx.BaseTransport | None = None):
        self.url, self.token, self.conta, self.transport = url.rstrip("/") + "/internal/channels", token, conta, transport

    def _r(self, metodo: str, caminho: str, **kw) -> dict:
        if not self.token:
            raise FunilErro("gateway sem token", 503)
        with httpx.Client(transport=self.transport, timeout=60) as h:
            r = h.request(metodo, self.url + caminho, headers={"Authorization": f"Bearer {self.token}"}, **kw)
        if r.status_code >= 400:
            raise FunilErro(f"gateway {r.status_code}: {r.text[:120]}", 502)
        return r.json() if r.content else {}

    def conectar(self, ref: str) -> dict:
        return self._r("POST", "/connections", json={"account_id": self.conta, "provider": "whatsapp", "actor_id": "admin",
                                                     "consent": {"accepted": True, "version": f"{ref}-2026-12"}, "login_flow": "qr"})

    def status(self, cid: str) -> dict:
        return self._r("GET", f"/connections/{cid}", params={"account_id": self.conta})

    def entrega(self, cid: str, url: str, segredo: str, ref: str) -> dict:
        return self._r("PUT", f"/connections/{cid}/delivery", json={"account_id": self.conta, "webhook_url": url,
                                                                   "webhook_secret": segredo, "inbox_ref": ref})

    def enviar(self, cid: str, conversa: str, texto: str, chave: str) -> dict:
        return self._r("POST", f"/connections/{cid}/send", json={"account_id": self.conta, "idempotency_key": chave,
                                                                "conversation_ref": conversa, "text": texto})


class IAZap:
    """Liga o bump de IA no WhatsApp a um funil. `prompt(lead)` devolve o papel da IA no produto (persona + o que ela sabe)."""

    def __init__(self, funil: Funil, conta: int, prompt: Callable[[dict], str], *, llm_base: str, llm_key: str = "",
                 modelo: str = "hermes-produtos", canais_url: str = "", canais_token: str = "", webhook_base: str = "",
                 bump: str = "zap", renovar: dict[str, str] | None = None, admin_chave: str = "", ligado: bool = False,
                 llm: Callable[[list[dict]], str] | None = None, transport: httpx.BaseTransport | None = None):
        self.f, self.prompt, self.bump, self.ligado = funil, prompt, bump, ligado
        self.llm_base, self.llm_key, self.modelo = llm_base.rstrip("/"), llm_key, modelo
        self.gw = Gateway(canais_url, canais_token, conta, transport)
        self.webhook_base, self.admin_chave = webhook_base.rstrip("/"), admin_chave
        self.renovar = renovar or {}  # {"BRL": "<oferta mensal>", "USD": "<oferta mensal em dólar>"}
        self._llm = llm
        for cmd in ESQUEMA.strip().split(";"):
            if cmd.strip():
                self.f.db.ex(cmd)

    # ------------------------------------------------------------------ casa (chip)
    def casa(self):
        return self.f.db.um("SELECT * FROM ia_casa WHERE id=1")

    def numero(self) -> str:
        k = self.casa()
        return k["numero"] if k and k["numero"] else ""

    def conectar(self) -> dict:
        view = self.gw.conectar(self.f.produto)
        con = view.get("connection") or view
        segredo = secrets.token_urlsafe(32)
        self.f.db.ex("DELETE FROM ia_casa WHERE id=1")
        self.f.db.ex("INSERT INTO ia_casa VALUES (1,?,?,?,?,?)", con["id"], con.get("state") or "pending_auth", "", segredo, time.time())
        self.gw.entrega(con["id"], f"{self.webhook_base}/hooks/ia-zap", segredo, f"{self.f.produto}-ia")
        return self._vista(view)

    def _vista(self, view: dict | None = None) -> dict:
        k = self.casa()
        if view:
            con = view.get("connection") or view
            num = re.sub(r"\D", "", str(con.get("external_label") or ""))
            self.f.db.ex("UPDATE ia_casa SET estado=?, numero=CASE WHEN ?<>'' THEN ? ELSE numero END, atualizado=? WHERE id=1",
                         con.get("state") or "pending_auth", num, num, time.time())
            k = self.casa()
        passo = (view or {}).get("step") or {}
        qr = str((passo.get("qr") or {}).get("data") or "")
        return {"estado": k["estado"] if k else "desligado", "numero": k["numero"] if k else "",
                "assinantes": self.f.db.um("SELECT COUNT(*) n FROM ia_assinantes WHERE ate>?", time.time())["n"],
                # o QR do chip nunca sai daqui para um serviço de terceiros: imagem pronta do gateway ou SVG gerado aqui
                "qr_img": qr if qr.startswith("data:image") else "", "qr_svg": qr_svg(qr) if qr and not qr.startswith("data:") else "",
                "codigo_pareamento": passo.get("pairing_code")}

    def estado(self) -> dict:
        k = self.casa()
        view = None
        if k and k["estado"] != "connected":
            try:
                view = self.gw.status(k["conexao"])
            except FunilErro as e:
                log.warning("status do chip: %s", e)
        return self._vista(view)

    # ------------------------------------------------------------------ assinantes
    def ativar(self, lead: dict, codigo: str) -> None:
        """Chamado pelo funil quando o bump é pago (ativar_bump). Gera o código de vínculo e soma 31 dias."""
        if codigo != self.bump:
            return
        a = self.f.db.um("SELECT * FROM ia_assinantes WHERE lead=?", lead["id"])
        agora = time.time()
        if a:
            self.f.db.ex("UPDATE ia_assinantes SET ate=?, avisado=0 WHERE lead=?", max(agora, a["ate"] or 0) + 31 * DIA, lead["id"])
            return
        d = lead["dados"]
        self.f.db.ex("INSERT INTO ia_assinantes (lead,email,whatsapp,lang,codigo_hash,conversa,desde,ate) VALUES (?,?,?,?,?,?,?,?)",
                     lead["id"], (d.get("email") or "").lower(), d.get("whatsapp") or "", lead.get("lang") or "pt",
                     _h(self.codigo(lead["id"])), None, agora, agora + 31 * DIA)

    def codigo(self, lead_id: str) -> str:
        """Código estável por compra (derivado do id do lead), para aparecer igual na tela e no e-mail."""
        n = int(hashlib.sha256(("zap:" + lead_id).encode()).hexdigest(), 16) % 10**6
        return f"ZAP-{n:06d}"

    def link(self, lead: dict) -> tuple[str, str] | None:
        """Texto e URL do botão de WhatsApp que vai na entrega (ou None sem chip/bump)."""
        num = self.numero()
        if not (self.ligado and num and self.f.db.um("SELECT 1 FROM ia_assinantes WHERE lead=?", lead["id"])):
            return None
        return TXT[idioma(lead.get("lang"))]["link"], f"https://wa.me/{num}?text={self.codigo(lead['id'])}"

    def renovar_link(self, lang: str) -> str:
        of = self.renovar.get("BRL" if lang == "pt" else "USD") or self.renovar.get("BRL") or ""
        return f"https://pay.cakto.com.br/{of}" if of else self.f.base_url

    def renovacao(self, corpo: dict) -> bool:
        """Webhook da Cakto da oferta mensal: estende quem pagou (por e-mail). Devolve True se tratou."""
        data = corpo.get("data") or {}
        if isinstance(data, list):
            data = data[0] if data else {}
        oferta = str((data.get("offer") or {}).get("id") or "")
        if oferta not in self.renovar.values() or corpo.get("event") not in ("purchase_approved", "subscription_renewed"):
            return False
        email = str((data.get("customer") or {}).get("email") or "").lower()
        a = self.f.db.um("SELECT * FROM ia_assinantes WHERE email=? ORDER BY ate DESC LIMIT 1", email) if email else None
        if a:
            self.f.db.ex("UPDATE ia_assinantes SET ate=?, avisado=0 WHERE lead=?", max(time.time(), a["ate"] or 0) + 31 * DIA, a["lead"])
        return True

    # ------------------------------------------------------------------ conversa
    def _enviar(self, conversa: str, texto: str, chave: str) -> None:
        k = self.casa()
        if k:
            try:
                self.gw.enviar(k["conexao"], conversa, texto, chave)
            except Exception as e:  # noqa: BLE001
                log.warning("envio falhou: %s", e)

    def _chat(self, msgs: list[dict]) -> str:
        if self._llm:
            return self._llm(msgs)
        r = httpx.post(self.llm_base + "/chat/completions", headers={"Authorization": f"Bearer {self.llm_key}"}, timeout=180,
                       json={"model": self.modelo, "messages": msgs, "temperature": 0.7, "max_tokens": 700})
        r.raise_for_status()
        return (r.json()["choices"][0]["message"]["content"] or "").strip()

    def tratar(self, conversa: str, texto: str, chave: str) -> None:
        a = self.f.db.um("SELECT * FROM ia_assinantes WHERE conversa=?", conversa)
        m = PADRAO.search(texto or "")
        if m and not a:
            a = self.f.db.um("SELECT * FROM ia_assinantes WHERE codigo_hash=? AND conversa IS NULL", _h("ZAP-" + m.group(1)))
            if not a:
                return self._enviar(conversa, TXT["pt"]["codigo_ruim"], chave + ":r")
            self.f.db.ex("UPDATE ia_assinantes SET conversa=? WHERE lead=?", conversa, a["lead"])
            lead = self.f.lead(a["lead"])
            nome = (lead["dados"].get("nome") or "").split(" ")[0]
            return self._enviar(conversa, TXT[idioma(a["lang"])]["vinculado"].format(nome=nome), chave + ":r")
        if not a:
            return self._enviar(conversa, TXT["pt"]["sem_vinculo"], chave + ":r")
        lang = idioma(a["lang"])
        if (a["ate"] or 0) < time.time():
            return self._enviar(conversa, TXT[lang]["vencido"].format(link=self.renovar_link(lang)), chave + ":r")
        lead = self.f.lead(a["lead"])
        hist = [(h["papel"], h["texto"]) for h in self.f.db.todos("SELECT papel, texto FROM ia_msgs WHERE lead=? ORDER BY id DESC LIMIT 16", a["lead"])]
        msgs = [{"role": "system", "content": self.prompt(lead) + "\n\n" + REGRAS.format(lingua=LINGUA[lang])
                 + "\n\nRespostas do cliente no quiz: " + json.dumps(lead["respostas"], ensure_ascii=False)[:1500]}]
        msgs += [{"role": p, "content": t} for p, t in reversed(hist)] + [{"role": "user", "content": texto[:2000]}]
        try:
            resp = self._chat(msgs)[:3500]
        except Exception as e:  # noqa: BLE001
            log.warning("IA falhou: %s", e)
            return self._enviar(conversa, TXT[lang]["ocupado"], chave + ":r")
        agora = time.time()
        self.f.db.ex("INSERT INTO ia_msgs (lead,papel,texto,quando) VALUES (?,?,?,?)", a["lead"], "user", texto[:2000], agora)
        self.f.db.ex("INSERT INTO ia_msgs (lead,papel,texto,quando) VALUES (?,?,?,?)", a["lead"], "assistant", resp, agora)
        self._enviar(conversa, resp, chave + ":r")

    def avisar_vencimento(self) -> int:
        """Manda uma vez o link de renovação para quem vence em até 3 dias. Devolve quantos avisou."""
        agora, n = time.time(), 0
        for a in self.f.db.todos("SELECT * FROM ia_assinantes WHERE conversa IS NOT NULL AND ate BETWEEN ? AND ? AND avisado=0",
                                 agora, agora + 3 * DIA):
            lang = idioma(a["lang"])
            dias = max(1, round((a["ate"] - agora) / DIA))
            self._enviar(a["conversa"], TXT[lang]["aviso"].format(dias=dias, link=self.renovar_link(lang)), f"aviso:{a['lead']}:{int(a['ate'])}")
            self.f.db.ex("UPDATE ia_assinantes SET avisado=? WHERE lead=?", agora, a["lead"])
            n += 1
        return n


def ligar(app, f: Funil, conta: int, prompt: Callable[[dict], str], prefixo: str, flag: str, *, llm_base: str = "",
          llm_key: str = "", modelo: str = "", bump: str = "zap", env: dict | None = None) -> IAZap:
    """Liga a IA no WhatsApp num funil já registrado, lendo o ambiente do produto:
    `{flag}`=1 vende o bump; `{prefixo}_CANAIS_URL`/`_CANAIS_TOKEN` (gateway); `{prefixo}_LLM_*` (Hermes); `IA_ZAP_ADMIN` (painel do
    chip); `{prefixo}_WEBHOOK_BASE` (endereço interno que o gateway chama; padrão: base_url); `{prefixo}_ZAP_RENOVAR` e `_ZAP_RENOVAR_USD` (oferta avulsa de 30 dias na Cakto, também usada para renovar).
    As rotas sobem mesmo com a venda desligada: o Lucas conecta o chip antes de ligar a flag."""
    import os
    e = (env if env is not None else os.environ).get
    renovar = {k: v for k, v in {"BRL": e(f"{prefixo}_ZAP_RENOVAR", ""), "USD": e(f"{prefixo}_ZAP_RENOVAR_USD", "")}.items() if v}
    ia = IAZap(f, conta, prompt, llm_base=llm_base or e(f"{prefixo}_LLM_BASE", "http://rt-hermes-produtos:8642/v1"),
               llm_key=llm_key or e(f"{prefixo}_LLM_KEY", ""), modelo=modelo or e(f"{prefixo}_LLM_MODELO", "hermes-produtos"),
               canais_url=e(f"{prefixo}_CANAIS_URL", "http://rt-gateway:8100"), canais_token=e(f"{prefixo}_CANAIS_TOKEN", ""),
               webhook_base=e(f"{prefixo}_WEBHOOK_BASE", "") or f.base_url, bump=bump, renovar=renovar, admin_chave=e("IA_ZAP_ADMIN", ""), ligado=e(flag) == "1")
    antes, links_antes, extra_antes = f.ativar_bump, f.links_entrega, f.webhook_extra

    def ativar(lead: dict, codigo: str):
        if antes:
            antes(lead, codigo)
        ia.ativar(lead, codigo)

    def links(lead: dict) -> list:
        lst = list(links_antes(lead) or []) if links_antes else []
        lk = ia.link(lead)
        return lst + ([lk] if lk else [])

    def extra(corpo: dict) -> bool:
        return ia.renovacao(corpo) or bool(extra_antes and extra_antes(corpo))

    f.ativar_bump, f.links_entrega, f.webhook_extra = ativar, links, extra
    return registrar_ia(app, ia)


def registrar_ia(app, ia: IAZap) -> IAZap:
    """Rotas: webhook do gateway, painel do chip (admin) e o laço de aviso de vencimento."""
    from fastapi.responses import HTMLResponse, JSONResponse

    @app.post("/hooks/ia-zap")
    async def ia_hook(request: Request, tarefas: BackgroundTasks):
        k = ia.casa()
        corpo = await request.body()
        if not k or not assinatura_ok(k["segredo"], request.headers.get("x-luar-timestamp", ""), request.headers.get("x-luar-signature", ""), corpo):
            return JSONResponse({"detail": "assinatura"}, status_code=401)
        ev = json.loads(corpo)
        eid = str(ev.get("event_id") or request.headers.get("x-luar-event-id") or "")
        if eid:
            if ia.f.db.um("SELECT 1 FROM ia_eventos WHERE id=?", eid):
                return {"ok": True, "repetido": True}
            ia.f.db.ex("INSERT INTO ia_eventos VALUES (?,?)", eid, time.time())
        tipo = ev.get("type")
        if tipo == "connection.state":
            st = (ev.get("state") or {}).get("state")
            if st:
                ia.f.db.ex("UPDATE ia_casa SET estado=?, atualizado=? WHERE id=1", st, time.time())
            return {"ok": True}
        if tipo != "message.created":
            return {"ok": True, "ignorado": tipo}
        conv, msg = ev.get("conversation") or {}, ev.get("message") or {}
        externo = str(conv.get("external_id") or "")
        if not externo or msg.get("direction") == "outgoing_echo":
            return {"ok": True}
        texto = str(msg.get("text") or "").strip() or "[o cliente mandou um anexo]"
        tarefas.add_task(ia.tratar, externo, texto, "msg:" + str(msg.get("external_id") or eid))
        return {"ok": True}

    def checar(chave: str):
        if not ia.admin_chave or not hmac.compare_digest(chave or "", ia.admin_chave):
            raise FunilErro("não autorizado", 401)

    @app.get("/admin/ia-zap", response_class=HTMLResponse)
    def ia_painel(chave: str = ""):
        try:
            checar(chave)
        except FunilErro:
            return HTMLResponse("<h1>401</h1>", status_code=401)
        return HTMLResponse(PAINEL.replace("{{PRODUTO}}", ia.f.marca))

    @app.get("/api/ia-zap/estado")
    def ia_estado(chave: str = ""):
        try:
            checar(chave)
            return ia.estado()
        except FunilErro as e:
            return JSONResponse({"detail": str(e)}, status_code=e.status)

    @app.post("/api/ia-zap/conectar")
    def ia_conectar(chave: str = ""):
        try:
            checar(chave)
            return ia.conectar()
        except FunilErro as e:
            return JSONResponse({"detail": str(e)}, status_code=e.status)

    def laco():
        while True:
            time.sleep(3600)
            try:
                ia.avisar_vencimento()
            except Exception as e:  # noqa: BLE001
                log.warning("aviso de vencimento: %s", e)

    threading.Thread(target=laco, daemon=True).start()
    app.state.ia_zap = ia
    return ia


PAINEL = """<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>IA no WhatsApp · {{PRODUTO}}</title><style>body{font-family:system-ui;background:#0f0f12;color:#eee;max-width:520px;margin:40px auto;padding:0 16px}
button{background:#22c55e;color:#000;border:0;border-radius:12px;padding:12px 18px;font-weight:700;cursor:pointer}img{background:#fff;padding:12px;border-radius:12px;width:280px}
.k{color:#9ca3af}</style></head><body><h1>IA no WhatsApp · {{PRODUTO}}</h1><p id="e" class="k">carregando…</p><div id="qr"></div>
<p><button id="c">Conectar chip (gerar QR)</button></p><script>
const k=new URLSearchParams(location.search).get('chave')||'';const q=(u,m)=>fetch(u+'?chave='+encodeURIComponent(k),{method:m||'GET'}).then(r=>r.json())
function mostra(s){document.getElementById('e').textContent='Estado: '+s.estado+(s.numero?' · número '+s.numero:'')+' · assinantes ativos: '+(s.assinantes||0);
document.getElementById('qr').innerHTML=s.qr_img?'<img src="'+s.qr_img+'">':(s.qr_svg?'<div style="background:#fff;padding:12px;border-radius:12px;width:280px">'+s.qr_svg+'</div>':(s.codigo_pareamento?'<h2>'+s.codigo_pareamento+'</h2>':''))}
const tick=()=>q('/api/ia-zap/estado').then(mostra);tick();setInterval(tick,4000)
document.getElementById('c').onclick=()=>q('/api/ia-zap/conectar','POST').then(mostra)</script></body></html>"""
