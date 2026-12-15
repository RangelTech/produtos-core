"""IA no WhatsApp do funil: vínculo por código, conversa no idioma, vencimento e renovação (gateway e IA falsos)."""
import hashlib, hmac, json, time
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from produtos_core import funil, ia_zap


def gateway_falso(enviados):
    def h(req: httpx.Request):
        p = req.url.path
        if p.endswith("/connections") and req.method == "POST":
            return httpx.Response(200, json={"connection": {"id": "c1", "state": "pending_auth"}, "step": {"qr": {"data": "2@abc"}}})
        if p.endswith("/delivery"):
            return httpx.Response(200, json={})
        if p.endswith("/send"):
            enviados.append(json.loads(req.content)["text"])
            return httpx.Response(200, json={})
        if "/connections/c1" in p:
            return httpx.Response(200, json={"connection": {"id": "c1", "state": "connected", "external_label": "+55 62 99999-0000"}})
        return httpx.Response(404)
    return httpx.MockTransport(h)


def montar(tmp_path):
    (tmp_path / "q").mkdir()
    (tmp_path / "q" / "tt.json").write_text(json.dumps({"titulo": "T", "passos": []}), encoding="utf-8")
    (tmp_path / "q" / "en").mkdir()
    (tmp_path / "q" / "en" / "tt.json").write_text(json.dumps({"titulo": "T", "passos": []}), encoding="utf-8")
    of = {"tt": {"principal": funil.Oferta("principal", "P", 9.9, "ofA"), "zap": funil.Oferta("zap", "IA", 14.9, "ofZ", recorrente=True)}}
    enviados, vistos = [], []
    f = funil.Funil(produto="t", marca="Marca", pasta_quizzes=str(tmp_path / "q"), pasta_dados=str(tmp_path / "d"), ofertas=of,
                    previa=lambda l: {}, gerar=lambda l, it: [], cakto=funil.Cakto("", ""), base_url="https://x", webhook_segredo="s")
    ia = ia_zap.IAZap(f, 7200001, lambda l: "Você é o coach.", llm_base="http://llm", canais_url="http://gw", canais_token="tk",
                      webhook_base="http://app", renovar={"BRL": "renBR", "USD": "renUS"}, admin_chave="adm", ligado=True,
                      llm=lambda m: (vistos.append(m), "Resposta da IA")[1], transport=gateway_falso(enviados))
    f.ativar_bump, f.links_entrega, f.webhook_extra = ia.ativar, lambda l: [x for x in [ia.link(l)] if x], ia.renovacao
    app = FastAPI(); funil.registrar(app, f); ia_zap.registrar_ia(app, ia)
    return TestClient(app), f, ia, enviados, vistos


def evento(c, ia, texto, n):
    corpo = json.dumps({"type": "message.created", "event_id": f"e{n}", "conversation": {"external_id": "conv1"},
                        "message": {"text": texto, "external_id": f"m{n}"}}).encode()
    ts = str(int(time.time()))
    sig = "sha256=" + hmac.new(ia.casa()["segredo"].encode(), f"{ts}.".encode() + corpo, hashlib.sha256).hexdigest()
    return c.post("/hooks/ia-zap", content=corpo, headers={"x-luar-timestamp": ts, "x-luar-signature": sig})


def test_fluxo_ia_zap(tmp_path):
    c, f, ia, enviados, vistos = montar(tmp_path)
    assert c.get("/admin/ia-zap?chave=errada").status_code == 401
    st = c.post("/api/ia-zap/conectar?chave=adm").json()
    assert st["qr_svg"].startswith("<svg") and "qrserver" not in json.dumps(st)
    assert c.get("/api/ia-zap/estado?chave=adm").json()["numero"] == "5562999990000"
    l = f.criar_lead("tt", {"objetivo": "x"}, {"nome": "Ana Souza", "email": "a@b.co"}, lang="en")
    lead = f.lead(l["lead"])
    ia.ativar(lead, "principal")
    assert ia.link(lead) is None  # só o bump de IA ativa
    ia.ativar(lead, "zap")
    t, u = ia.link(lead)
    cod = ia.codigo(lead["id"])
    assert t == "Talk to the AI on WhatsApp" and u == f"https://wa.me/5562999990000?text={cod}"
    assert evento(c, ia, "oi", 1).status_code == 200 and "ZAP-000000" in enviados[-1]  # sem vínculo: pede o código
    evento(c, ia, "ZAP-999999", 2); assert "Não achei" in enviados[-1]  # código errado
    evento(c, ia, f"meu código {cod}", 3); assert enviados[-1].startswith("All set, Ana")
    evento(c, ia, "what should I eat?", 4)
    assert enviados[-1] == "Resposta da IA" and "English" in vistos[-1][0]["content"] and "coach" in vistos[-1][0]["content"]
    evento(c, ia, "and dinner?", 5)
    assert [m["role"] for m in vistos[-1]][1:] == ["user", "assistant", "user"]  # histórico vai junto
    assert evento(c, ia, "and dinner?", 5).json()["repetido"]  # evento repetido não responde duas vezes
    f.db.ex("UPDATE ia_assinantes SET ate=?", time.time() + 86400)
    assert ia.avisar_vencimento() == 1 and "pay.cakto.com.br/renUS" in enviados[-1] and ia.avisar_vencimento() == 0
    f.db.ex("UPDATE ia_assinantes SET ate=?", time.time() - 10)
    evento(c, ia, "hello?", 6); assert "expired" in enviados[-1]
    r = c.post("/api/funil/cakto", json={"secret": "s", "event": "purchase_approved", "data": {"id": "outro", "offer": {"id": "renUS"},
                                                                                              "customer": {"email": "A@b.co"}}})
    assert r.json()["ok"] == "ok"
    assert f.db.um("SELECT ate FROM ia_assinantes")["ate"] > time.time() + 30 * 86400
    sem_sig = c.post("/hooks/ia-zap", content=b"{}", headers={"x-luar-timestamp": "1", "x-luar-signature": "x"})
    assert sem_sig.status_code == 401


def test_ligar_le_ambiente_e_encadeia(tmp_path):
    (tmp_path / "q").mkdir()
    (tmp_path / "q" / "tt.json").write_text(json.dumps({"titulo": "T", "passos": []}), encoding="utf-8")
    of = {"tt": {"principal": funil.Oferta("principal", "P", 9.9, "ofA"), "zap": funil.Oferta("zap", "IA", 14.9, "ofZ")}}
    f = funil.Funil(produto="t", marca="M", pasta_quizzes=str(tmp_path / "q"), pasta_dados=str(tmp_path / "d"), ofertas=of,
                    previa=lambda l: {}, gerar=lambda l, it: [], cakto=funil.Cakto("", ""), base_url="https://x", webhook_segredo="s")
    chamadas = []
    f.ativar_bump = lambda l, c: chamadas.append(c)
    app = FastAPI(); funil.registrar(app, f)
    env = {"PX_ZAP": "1", "PX_CANAIS_TOKEN": "tk", "IA_ZAP_ADMIN": "adm", "PX_ZAP_RENOVAR": "renBR"}
    ia = ia_zap.ligar(app, f, 7200009, lambda l: "p", "PX", "PX_ZAP", env=env)
    assert ia.ligado and ia.gw.url == "http://rt-gateway:8100/internal/channels" and ia.renovar == {"BRL": "renBR"}
    assert ia.llm_base == "http://rt-hermes-produtos:8642/v1" and ia.webhook_base == "https://x"
    l = f.criar_lead("tt", {}, {"nome": "Ana", "email": "a@b.co"})
    f.ativar_bump(f.lead(l["lead"]), "zap")
    assert chamadas == ["zap"] and f.db.um("SELECT 1 FROM ia_assinantes")
    assert f.links_entrega(f.lead(l["lead"])) == []  # sem chip conectado, sem botão
    assert f.webhook_extra({"event": "purchase_approved", "data": {"offer": {"id": "renBR"}, "customer": {"email": "a@b.co"}}})
    assert not ia_zap.ligar(FastAPI(), f, 7200009, lambda l: "p", "PX", "PX_ZAP", env={}).ligado
    assert ia_zap.ligar(FastAPI(), f, 7200009, lambda l: "p", "PX", "PX_ZAP", env={"PX_WEBHOOK_BASE": "http://app:8000"}).webhook_base == "http://app:8000"
