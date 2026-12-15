"""Funil de entrega rápida: quiz → lead → Pix → aprovação → entrega (Cakto simulada)."""
import json, time
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from produtos_core import funil

CPF = "52998224725"


def cakto_falsa(estado):
    def h(req: httpx.Request):
        if req.url.path.endswith("/token/"):
            return httpx.Response(200, json={"access_token": "t", "expires_in": 36000})
        if req.url.path.endswith("/payments/") and req.method == "POST":
            estado["corpo"] = json.loads(req.content)
            return httpx.Response(201, json={"id": "ped1", "status": "waiting_payment", "pix": {"qrCode": "000201PIX"}})
        if "/orders/" in req.url.path:
            return httpx.Response(200, json={"id": "ped1", "status": estado.get("status", "waiting_payment")})
        return httpx.Response(404)
    return httpx.MockTransport(h)


def montar(tmp_path, estado, ativados=None, emails=None):
    (tmp_path / "q").mkdir()
    (tmp_path / "q" / "teste.json").write_text(json.dumps({"titulo": "Teste", "passos": [{"id": "x", "tipo": "escolha", "pergunta": "?", "opcoes": [{"v": "a", "t": "A"}]}]}), encoding="utf-8")
    of = {"teste": {"principal": funil.Oferta("principal", "Plano", 9.9, "ofA"), "zap": funil.Oferta("zap", "Zap", 14.9, "ofZ", recorrente=True)}}
    f = funil.Funil(produto="t", marca="Marca", pasta_quizzes=str(tmp_path / "q"), pasta_dados=str(tmp_path / "d"), ofertas=of,
                    previa=lambda l: {"titulo": "Oi " + l["dados"].get("nome", "")}, gerar=lambda l, it: [("plano.pdf", b"%PDF-1.4 x", "application/pdf")],
                    cakto=funil.Cakto("id", "sec", transport=cakto_falsa(estado)), base_url="https://x", webhook_segredo="s3",
                    combos={"teste": {"zap": "ofAZ"}},
                    enviar_email=(lambda to, a, h: emails.append((to, a))) if emails is not None else None,
                    ativar_bump=(lambda l, i: ativados.append(i)) if ativados is not None else None)
    app = FastAPI(); funil.registrar(app, f)
    return TestClient(app), f


def esperar_entrega(c, pid):
    for _ in range(50):
        s = c.get(f"/api/funil/status/{pid}").json()
        if s["arquivos"]:
            return s
        time.sleep(0.05)
    return s


def test_fluxo_completo_pix(tmp_path):
    estado, ativ, mails = {}, [], []
    c, f = montar(tmp_path, estado, ativ, mails)
    assert c.get("/q/teste").status_code == 200
    q = c.get("/api/funil/quiz/teste").json()
    assert all(o["oferta_cakto"] is None for o in q["ofertas"])  # id da oferta não vaza
    l = c.post("/api/funil/lead", json={"porta": "teste", "respostas": {"x": "a"}, "dados": {"nome": "Ana Souza", "email": "a@b.co"}}).json()
    assert l["previa"]["titulo"] == "Oi Ana Souza"
    p = c.post("/api/funil/pagar", json={"lead": l["lead"], "itens": ["zap", "naoexiste"], "metodo": "pix", "fingerprint": "abcdefgh12",
                                         "cliente": {"nome": "Ana Souza", "email": "a@b.co", "whatsapp": "62999998888", "cpf": CPF}}).json()
    assert p["pix"]["copia_e_cola"] == "000201PIX" and p["valor"] == 24.8
    assert [i["offerId"] for i in estado["corpo"]["items"]] == ["ofAZ"]  # 1 item por cobrança: oferta-combo
    assert c.get(f"/api/funil/status/{p['id']}").json()["pago"] is False
    estado["status"] = "paid"
    s = esperar_entrega(c, p["id"])
    assert s["pago"] and s["arquivos"]
    assert c.get(s["arquivos"][0]).content.startswith(b"%PDF")
    assert ativ == ["zap"] and mails and mails[0][0] == "a@b.co"


def test_webhook_confirma_e_valida_segredo(tmp_path):
    estado = {}
    c, f = montar(tmp_path, estado)
    l = c.post("/api/funil/lead", json={"porta": "teste", "respostas": {}, "dados": {"nome": "Ana Souza"}}).json()
    p = c.post("/api/funil/pagar", json={"lead": l["lead"], "itens": [], "metodo": "pix", "fingerprint": "abcdefgh12",
                                         "cliente": {"nome": "Ana Souza", "email": "a@b.co", "whatsapp": "62999998888", "cpf": CPF}}).json()
    assert c.post("/api/funil/cakto", json={"secret": "errado", "event": "purchase_approved", "data": {"id": p["id"]}}).status_code == 401
    assert c.post("/api/funil/cakto", json={"secret": "s3", "event": "purchase_approved", "data": {"id": "outro"}}).json()["ok"] == "ignorado"
    assert c.post("/api/funil/cakto", json={"secret": "s3", "event": "purchase_approved", "data": {"id": p["id"]}}).json()["ok"] == "ok"
    assert esperar_entrega(c, p["id"])["arquivos"]


def test_validacoes(tmp_path):
    c, f = montar(tmp_path, {})
    assert c.get("/api/funil/quiz/../x").status_code == 404
    assert c.get("/q/naoexiste").status_code == 404
    l = c.post("/api/funil/lead", json={"porta": "teste", "respostas": {}, "dados": {}}).json()
    r = c.post("/api/funil/pagar", json={"lead": l["lead"], "metodo": "pix", "fingerprint": "abcdefgh12",
                                         "cliente": {"nome": "Ana Souza", "email": "a@b.co", "whatsapp": "62999998888", "cpf": "11111111111"}})
    assert r.status_code == 400 and "CPF" in r.json()["detail"]
    assert c.get("/e/../../etc/passwd").status_code == 404


def test_combo_inexistente_da_erro_claro(tmp_path):
    estado = {}
    c, f = montar(tmp_path, estado)
    f.combos = {}
    l = c.post("/api/funil/lead", json={"porta": "teste", "respostas": {"x": "a"}, "dados": {"nome": "Ana Souza", "email": "a@b.co"}}).json()
    r = c.post("/api/funil/pagar", json={"lead": l["lead"], "itens": ["zap"], "metodo": "pix", "fingerprint": "abcdefgh12",
                                         "cliente": {"nome": "Ana Souza", "email": "a@b.co", "whatsapp": "62999998888", "cpf": CPF}})
    assert r.status_code == 400 and "combinação" in r.json()["detail"]


def test_global_ingles_em_dolar_so_cartao(tmp_path):
    estado = {}
    (tmp_path / "q").mkdir()
    (tmp_path / "q" / "teste.json").write_text(json.dumps({"titulo": "Teste", "passos": []}), encoding="utf-8")
    (tmp_path / "q" / "en").mkdir()
    (tmp_path / "q" / "en" / "teste.json").write_text(json.dumps({"titulo": "Test", "passos": []}), encoding="utf-8")
    of = {"teste": {"principal": funil.Oferta("principal", "Plan", 9.9, "ofA", preco_usd=4.9, oferta_usd="ofUSD"),
                    "guia": funil.Oferta("guia", "Guide", 5.0, "ofG", preco_usd=2.9, oferta_usd="ofGU")}}
    f = funil.Funil(produto="t", marca="Marca", pasta_quizzes=str(tmp_path / "q"), pasta_dados=str(tmp_path / "d"), ofertas=of,
                    previa=lambda l: {"titulo": l["lang"]}, gerar=lambda l, it: [], cakto=funil.Cakto("id", "sec", transport=cakto_falsa(estado)),
                    base_url="https://x", combos={"teste": {"guia": "ofAG"}}, combos_usd={"teste": {"guia": "ofAGU"}})
    app = FastAPI(); funil.registrar(app, f); c = TestClient(app)
    q = c.get("/api/funil/quiz/teste?lang=en").json()
    assert q["lang"] == "en" and q["moeda"] == "USD" and q["titulo"] == "Test" and q["idiomas"] == ["pt", "en"]
    assert [o["preco"] for o in q["ofertas"]] == [4.9, 2.9] and "oferta_usd" not in q["ofertas"][0]
    assert c.get("/api/funil/quiz/teste?lang=fr").json()["lang"] == "pt"  # sem tradução: português
    assert 'lang="en"' in c.get("/en/q/teste").text and c.get("/xx/q/teste").status_code == 404
    l = c.post("/api/funil/lead", json={"porta": "teste", "respostas": {}, "dados": {"nome": "John Smith", "_lang": "zz"}, "lang": "en"}).json()
    assert l["previa"]["titulo"] == "en"
    cli = {"nome": "John Smith", "email": "j@x.co", "whatsapp": "+1 202 555 0123"}
    r = c.post("/api/funil/pagar", json={"lead": l["lead"], "itens": [], "metodo": "pix", "fingerprint": "abcdefgh12", "cliente": cli})
    assert r.status_code == 400 and "card only" in r.json()["detail"]
    r = c.post("/api/funil/pagar", json={"lead": l["lead"], "itens": ["guia"], "metodo": "credit_card", "fingerprint": "abcdefgh12",
                                         "cliente": cli, "card_token": "tk", "antifraude": "af"}).json()
    corpo = estado["corpo"]
    assert corpo["items"][0]["offerId"] == "ofAGU" and "docType" not in corpo["customer"] and corpo["customer"]["phone"] == "12025550123"
    assert r["valor"] == 7.8
    pt = c.get("/api/funil/quiz/teste").json()
    assert pt["moeda"] == "BRL" and pt["ofertas"][0]["preco"] == 9.9


def test_compra_vai_para_api_de_conversoes(tmp_path, monkeypatch):
    enviados = []
    monkeypatch.setattr(funil.httpx, "post", lambda url, **kw: enviados.append((url, kw)) or httpx.Response(200, json={}))
    estado = {}
    c, f = montar(tmp_path, estado)
    f.pixel_id, f.capi_token = "123", "tok"
    l = c.post("/api/funil/lead", json={"porta": "teste", "respostas": {"x": "a"}, "dados": {"nome": "Ana Souza", "email": "A@b.co", "_fbp": "x"},
                                        "meta": {"fbp": "fb.1.1700000000.999", "fbc": "lixo"}}).json()
    p = c.post("/api/funil/pagar", json={"lead": l["lead"], "itens": [], "metodo": "pix", "fingerprint": "abcdefgh12",
                                         "cliente": {"nome": "Ana Souza", "email": "a@b.co", "whatsapp": "62999998888", "cpf": CPF}},
               headers={"user-agent": "Navegador/1.0"}).json()
    estado["status"] = "paid"
    esperar_entrega(c, p["id"])
    c.get(f"/api/funil/status/{p['id']}")  # segunda confirmação não manda de novo
    for _ in range(50):
        if enviados:
            break
        time.sleep(0.05)
    assert len(enviados) == 1
    url, kw = enviados[0]
    assert url.endswith("/123/events") and kw["params"]["access_token"] == "tok"
    ev = kw["json"]["data"][0]
    assert ev["event_name"] == "Purchase" and ev["event_id"] == p["id"] and ev["custom_data"]["value"] == 9.9
    ud = ev["user_data"]
    import hashlib
    assert ud["em"] == [hashlib.sha256(b"a@b.co").hexdigest()]
    assert ud["fbp"] == "fb.1.1700000000.999" and "fbc" not in ud  # cookie inválido não passa
    assert ud["client_user_agent"] == "Navegador/1.0" and "Ana" not in json.dumps(ud)


def test_sem_token_nao_manda_conversao(tmp_path, monkeypatch):
    enviados = []
    monkeypatch.setattr(funil.httpx, "post", lambda url, **kw: enviados.append(url))
    monkeypatch.delenv("META_CAPI_TOKEN", raising=False)
    estado = {}
    c, f = montar(tmp_path, estado)
    f.pixel_id = "123"
    l = c.post("/api/funil/lead", json={"porta": "teste", "respostas": {"x": "a"}, "dados": {"nome": "Ana Souza", "email": "a@b.co"}}).json()
    p = c.post("/api/funil/pagar", json={"lead": l["lead"], "itens": [], "metodo": "pix", "fingerprint": "abcdefgh12",
                                         "cliente": {"nome": "Ana Souza", "email": "a@b.co", "whatsapp": "62999998888", "cpf": CPF}}).json()
    estado["status"] = "paid"
    esperar_entrega(c, p["id"])
    time.sleep(0.2)
    assert enviados == []
