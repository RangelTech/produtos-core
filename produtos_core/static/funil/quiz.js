// Funil de entrega rápida (produtos-core, spec 106): quiz → dados → prévia → checkout transparente → entrega.
(() => {
  const porta = document.body.dataset.porta
  const app = document.getElementById('app')
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]))
  const dig = (s) => String(s || '').replace(/\D/g, '')
  const brl = (v) => 'R$ ' + Number(v).toFixed(2).replace('.', ',')
  const params = new URLSearchParams(location.search)
  let Q = null, passos = [], i = 0, lead = null, previa = null, sdk = null
  const R = {}, D = {}
  let fp = ''
  try { fp = localStorage.getItem('funil_fp') || '' } catch {}
  if (!fp) { fp = (crypto.randomUUID ? crypto.randomUUID() : Date.now() + Math.random().toString(16).slice(2)).replace(/[^\w-]/g, ''); try { localStorage.setItem('funil_fp', fp) } catch {} }

  const px = (ev, dados) => { try { window.fbq && fbq('track', ev, dados || {}) } catch {} }
  const sub = (t) => esc(t).replace(/\{nome\}/g, esc((D.nome || R.nome || '').split(' ')[0] || ''))
  const progresso = () => { const n = passos.filter(visivel).length; const k = passos.slice(0, i).filter(visivel).length; document.getElementById('progresso').style.width = Math.min(100, Math.round(100 * k / Math.max(1, n))) + '%' }
  const visivel = (p) => !p.se || [].concat(R[p.se.id] || []).some((v) => p.se.em.includes(v))

  function tema(t) {
    const r = document.documentElement.style
    const mapa = { fundo: '--fundo', card: '--card', card2: '--card2', linha: '--linha', texto: '--texto', suave: '--suave', apagado: '--apagado', cor: '--cor', cor2: '--cor2' }
    Object.entries(mapa).forEach(([k, v]) => t[k] && r.setProperty(v, t[k]))
    if (t.titulo) r.setProperty('--titulo', t.titulo)
    if (t.imagem) { const f = document.querySelector('.fundo'); f.classList.add('img'); f.style.backgroundImage = `url("${String(t.imagem).replace(/["\\]/g, '')}")` }
  }
  function pixel(id) {
    if (!id) return
    !function (f, b, e, v, n, t, s) { if (f.fbq) return; n = f.fbq = function () { n.callMethod ? n.callMethod.apply(n, arguments) : n.queue.push(arguments) }; if (!f._fbq) f._fbq = n; n.push = n; n.loaded = !0; n.version = '2.0'; n.queue = []; t = b.createElement(e); t.async = !0; t.src = v; s = b.getElementsByTagName(e)[0]; s.parentNode.insertBefore(t, s) }(window, document, 'script', 'https://connect.facebook.net/en_US/fbevents.js')
    fbq('init', id); fbq('track', 'PageView')
  }

  fetch('/api/funil/quiz/' + porta).then((r) => r.ok ? r.json() : Promise.reject(r)).then((q) => {
    Q = q; passos = q.passos || []
    tema(q.tema || {}); pixel(q.pixel_id)
    document.getElementById('marca').textContent = q.marca || ''
    document.getElementById('rodape').textContent = q.rodape || (q.marca + ' · pagamento seguro pela Cakto')
    document.title = q.titulo_pagina || q.titulo || q.marca
    px('ViewContent', { content_name: porta })
    if (q.capa) capa(); else mostrar()
  }).catch(() => { app.innerHTML = '<div class="tela"><h2>Página não encontrada</h2></div>' })

  function capa() {
    const c = Q.capa
    app.innerHTML = `<section class="tela">
      ${c.imagem ? `<img class="capa-img" src="${esc(c.imagem)}" alt="">` : ''}
      <h1>${sub(c.titulo)}</h1><p class="sub">${sub(c.texto || '')}</p>
      <div class="selos">${(c.selos || []).map((s) => `<span class="selo">${esc(s)}</span>`).join('')}</div>
      <button class="btn" id="ir">${esc(c.botao || 'Começar')}</button>
      ${c.nota ? `<p class="ajuda" style="text-align:center;margin-top:14px">${esc(c.nota)}</p>` : ''}</section>`
    document.getElementById('ir').onclick = () => mostrar()
  }

  function avancar() { do { i++ } while (i < passos.length && !visivel(passos[i])); mostrar() }
  function voltar() { do { i-- } while (i > 0 && !visivel(passos[i])); if (i < 0) { i = 0; return Q.capa ? capa() : mostrar() } mostrar() }
  const btnVoltar = () => i > 0 ? '<button class="voltar" id="volta">← voltar</button>' : ''
  const ligarVoltar = () => { const b = document.getElementById('volta'); if (b) b.onclick = voltar }

  function mostrar() {
    window.scrollTo({ top: 0 })
    while (i < passos.length && !visivel(passos[i])) i++
    if (i >= passos.length) return enviarLead()
    progresso()
    const p = passos[i]
    const f = { escolha, multi, texto: campo, data: campo, hora: campo, numero: campo, info, carregando, dados }[p.tipo]
    f ? f(p) : avancar()
  }

  function escolha(p) {
    app.innerHTML = `<section class="tela"><h2>${sub(p.pergunta)}</h2>${p.ajuda ? `<p class="ajuda">${sub(p.ajuda)}</p>` : ''}
      <div class="opcoes ${p.grade ? 'grade' : ''}">${p.opcoes.map((o, k) => `<button class="op" data-k="${k}">${o.e ? `<span class="ic">${esc(o.e)}</span>` : ''}<span>${esc(o.t)}${o.d ? `<small>${esc(o.d)}</small>` : ''}</span></button>`).join('')}</div>${btnVoltar()}</section>`
    let foi = false  // toque duplo não pula a próxima pergunta
    app.querySelectorAll('.op').forEach((b) => b.onclick = () => { if (foi) return; foi = true; b.classList.add('sel'); R[p.id] = p.opcoes[+b.dataset.k].v; setTimeout(avancar, 220) })
    ligarVoltar()
  }
  function multi(p) {
    const sel = new Set([].concat(R[p.id] || []))
    app.innerHTML = `<section class="tela"><h2>${sub(p.pergunta)}</h2><p class="ajuda">${sub(p.ajuda || 'Pode marcar mais de uma')}</p>
      <div class="opcoes">${p.opcoes.map((o, k) => `<button class="op ${sel.has(o.v) ? 'sel' : ''}" data-k="${k}">${o.e ? `<span class="ic">${esc(o.e)}</span>` : ''}<span>${esc(o.t)}</span></button>`).join('')}</div>
      <button class="btn" id="seg" ${sel.size ? '' : 'disabled'}>Continuar</button>${btnVoltar()}</section>`
    app.querySelectorAll('.op').forEach((b) => b.onclick = () => { const v = p.opcoes[+b.dataset.k].v; sel.has(v) ? sel.delete(v) : sel.add(v); b.classList.toggle('sel'); document.getElementById('seg').disabled = !sel.size })
    document.getElementById('seg').onclick = () => { R[p.id] = [...sel]; avancar() }
    ligarVoltar()
  }
  function campo(p) {
    const tipo = { data: 'date', hora: 'time', numero: 'number' }[p.tipo] || 'text'
    app.innerHTML = `<section class="tela"><h2>${sub(p.pergunta)}</h2>${p.ajuda ? `<p class="ajuda">${sub(p.ajuda)}</p>` : ''}
      <form id="f"><div class="campo"><input id="v" type="${tipo}" ${p.placeholder ? `placeholder="${esc(p.placeholder)}"` : ''} value="${esc(R[p.id] || '')}" ${p.opcional ? '' : 'required'} ${tipo === 'text' ? 'autocomplete="off"' : ''}></div>
      ${p.opcional ? `<button type="button" class="btn sec" id="pula">${esc(p.pular || 'Não sei')}</button>` : ''}
      <button class="btn">Continuar</button></form>${btnVoltar()}</section>`
    const v = document.getElementById('v'); setTimeout(() => v.focus(), 50)
    document.getElementById('f').onsubmit = (e) => { e.preventDefault(); const x = v.value.trim(); if (!x && !p.opcional) return; if (p.min && x.length < p.min) return v.focus(); R[p.id] = x; if (p.id === 'nome') D.nome = x; avancar() }
    const pula = document.getElementById('pula'); if (pula) pula.onclick = () => { R[p.id] = ''; avancar() }
    ligarVoltar()
  }
  function info(p) {
    app.innerHTML = `<section class="tela"><div class="info">${p.numero ? `<div class="grande">${esc(p.numero)}</div>` : ''}<h2>${sub(p.titulo)}</h2><p class="sub" style="margin:0">${sub(p.texto)}</p>${p.fonte ? `<p class="fonte">Fonte: ${esc(p.fonte)}</p>` : ''}</div>
      <button class="btn" id="seg">${esc(p.botao || 'Continuar')}</button>${btnVoltar()}</section>`
    document.getElementById('seg').onclick = avancar; ligarVoltar()
  }
  function carregando(p) {
    const itens = p.itens || ['Analisando suas respostas']
    app.innerHTML = `<section class="tela"><h2>${sub(p.titulo || 'Preparando seu resultado')}</h2><div class="anel" id="anel"><span id="pct">0%</span></div>
      <div class="analise">${itens.map((t) => `<div>${sub(t)}</div>`).join('')}</div></section>`
    const linhas = app.querySelectorAll('.analise div'), total = (p.segundos || 6) * 1000, t0 = Date.now()
    const tique = () => { const k = Math.min(1, (Date.now() - t0) / total); document.getElementById('anel').style.setProperty('--p', Math.round(k * 100) + '%'); document.getElementById('pct').textContent = Math.round(k * 100) + '%'; linhas.forEach((l, j) => l.classList.toggle('feito', k >= (j + 1) / linhas.length)); k < 1 ? requestAnimationFrame(tique) : setTimeout(avancar, 350) }
    tique()
  }
  function dados(p) {
    const campos = p.campos || ['nome', 'email']
    const rot = { nome: 'Seu nome completo', email: 'Seu melhor e-mail', whatsapp: 'WhatsApp com DDD' }
    const tipo = { email: 'email', whatsapp: 'tel' }
    app.innerHTML = `<section class="tela"><h2>${sub(p.pergunta || 'Para onde envio o seu resultado?')}</h2><p class="ajuda">${sub(p.ajuda || 'Seus dados ficam só com a gente.')}</p>
      <form id="f">${campos.map((c) => `<div class="campo"><label for="c_${c}">${rot[c] || c}</label><input id="c_${c}" type="${tipo[c] || 'text'}" value="${esc(D[c] || (c === 'nome' ? R.nome || '' : ''))}" ${c === 'whatsapp' && p.whats_opcional ? '' : 'required'}></div>`).join('')}
      <button class="btn">${esc(p.botao || 'Ver meu resultado')}</button><p class="msg" id="msg"></p></form>${btnVoltar()}</section>`
    const w = document.getElementById('c_whatsapp'); if (w) w.addEventListener('input', () => { const d = dig(w.value).slice(0, 11); w.value = d.replace(/(\d{2})(\d)/, '($1) $2').replace(/(\d{5})(\d{1,4})$/, '$1-$2') })
    document.getElementById('f').onsubmit = (e) => {
      e.preventDefault(); const m = document.getElementById('msg')
      for (const c of campos) D[c] = document.getElementById('c_' + c).value.trim()
      if (D.nome && D.nome.split(/\s+/).length < 2) { m.className = 'msg erro'; return m.textContent = 'Escreve nome e sobrenome.' }
      if (D.email && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(D.email)) { m.className = 'msg erro'; return m.textContent = 'Confere o e-mail.' }
      if (w && w.required && dig(D.whatsapp).length < 10) { m.className = 'msg erro'; return m.textContent = 'Confere o WhatsApp com DDD.' }
      px('Lead', { content_name: porta }); avancar()
    }
    ligarVoltar()
  }

  async function enviarLead() {
    document.getElementById('progresso').style.width = '100%'
    app.innerHTML = '<section class="tela"><div class="carregando-ini">Montando o seu resultado…</div></section>'
    try {
      const r = await fetch('/api/funil/lead', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ porta, respostas: R, dados: D, origem: params.toString().slice(0, 200) }) })
      const j = await r.json(); if (!r.ok) throw new Error(j.detail || 'erro')
      lead = j.lead; previa = j.previa; resultado()
    } catch (e) { app.innerHTML = `<section class="tela"><h2>Ops</h2><p class="sub">${esc(e.message)}</p><button class="btn" onclick="location.reload()">Refazer</button></section>` }
  }

  function resultado() {
    const pv = previa || {}, ofs = Q.ofertas || [], prin = ofs.find((o) => o.codigo === 'principal'), bumps = ofs.filter((o) => o.codigo !== 'principal')
    const res = Q.resultado || {}
    app.innerHTML = `<section class="tela">
      <div class="res-cab"><p class="marca">${esc(res.selo || 'Seu resultado')}</p><h1>${sub(pv.titulo || res.titulo || '')}</h1>${pv.subtitulo ? `<p class="sub">${sub(pv.subtitulo)}</p>` : ''}</div>
      ${(pv.destaques || []).length ? `<div class="destaques">${pv.destaques.map((d) => `<div class="dest"><b>${esc(d.valor)}</b><span>${esc(d.rotulo)}</span></div>`).join('')}</div>` : ''}
      ${pv.texto ? `<div class="texto-res">${String(pv.texto).split('\n').filter(Boolean).map((t) => `<p>${sub(t)}</p>`).join('')}</div>` : ''}
      ${(pv.bloqueado || []).map((b) => `<div class="bloq"><div class="borrado">${esc(b.texto || 'Conteúdo exclusivo do seu material completo. '.repeat(6))}</div><div class="cadeado"><div><b>${esc(b.titulo)}</b><span class="ajuda">no seu material completo</span></div></div></div>`).join('')}
      ${prin ? `<div class="oferta" id="oferta">
        ${res.contador ? `<p class="contador" id="cont"></p>` : ''}
        <p class="nome">${esc(prin.nome)}</p><p class="desc">${esc(prin.descricao)}</p>
        <div class="preco">${prin.de ? `<s>${brl(prin.de)}</s>` : ''}<b>${brl(prin.preco)}</b></div>
        <ul class="inclui">${(res.inclui || []).map((t) => `<li>${sub(t)}</li>`).join('')}</ul>
        ${bumps.map((b) => `<label class="bump"><input type="checkbox" data-c="${esc(b.codigo)}" data-p="${b.preco}" ${b.marcado ? 'checked' : ''}><span><span class="tag">${b.recorrente ? 'POR MÊS' : 'OFERTA ÚNICA'}</span><b>${esc(b.nome)} · + ${brl(b.preco)}${b.recorrente ? '/mês' : ''}</b><small>${esc(b.descricao)}</small></span></label>`).join('')}
        <form id="ck" autocomplete="on">
          <div class="campo"><label for="k_nome">Nome completo</label><input id="k_nome" value="${esc(D.nome || '')}" required autocomplete="name"></div>
          <div class="campo"><label for="k_email">E-mail (o material chega aqui)</label><input id="k_email" type="email" value="${esc(D.email || '')}" required autocomplete="email"></div>
          <div class="linha2"><div class="campo"><label for="k_whats">WhatsApp</label><input id="k_whats" type="tel" value="${esc(D.whatsapp || '')}" required autocomplete="tel"></div>
          <div class="campo"><label for="k_cpf">CPF</label><input id="k_cpf" inputmode="numeric" required></div></div>
          <div class="abas"><button type="button" data-m="pix" aria-pressed="true">Pix</button><button type="button" data-m="credit_card" aria-pressed="false">Cartão</button></div>
          <div id="cartao" hidden>
            <div class="campo"><label for="k_cnum">Número do cartão</label><input id="k_cnum" inputmode="numeric" autocomplete="cc-number"></div>
            <div class="linha2"><div class="campo"><label for="k_cval">Validade</label><input id="k_cval" placeholder="MM/AA" inputmode="numeric" autocomplete="cc-exp"></div>
            <div class="campo"><label for="k_ccvv">CVV</label><input id="k_ccvv" inputmode="numeric" autocomplete="cc-csc"></div></div>
            <div class="campo"><label for="k_cnome">Nome impresso no cartão</label><input id="k_cnome" autocomplete="cc-name"></div>
          </div>
          <div class="total"><span>Total</span><span id="tot">${brl(prin.preco)}</span></div>
          <button class="btn" id="pagar">${esc(res.botao || 'Quero o meu agora')}</button>
          <p class="msg" id="msg"></p>
          <div class="seguro"><span>Pagamento seguro</span><span>Entrega na hora</span><span>${esc(res.garantia_curta || 'Garantia de 7 dias')}</span></div>
        </form>
        <div id="v-pix" class="pix" hidden><h2>Pague com Pix</h2><p class="valor-pix" id="vpix"></p><p class="ajuda">Abra o app do banco, escolha Pix copia e cola ou leia o QR.</p><div class="qr" id="qr"></div><textarea id="copia" readonly></textarea><button class="btn" id="copiar" type="button">Copiar código Pix</button><div class="espera"><i></i>Esperando o pagamento… a entrega aparece aqui sozinha</div></div>
        <div id="v-ok" class="ok" hidden><div class="check"></div><h2>Pagamento aprovado!</h2><p class="sub" id="ok-txt">Gerando o seu material…</p><div class="arquivos" id="arqs"></div></div>
      </div>` : ''}
      ${res.garantia ? `<div class="garantia"><div><b>Garantia</b><br>${esc(res.garantia)}</div></div>` : ''}
      ${(res.depoimentos || []).map((d) => `<div class="depo">“${esc(d.t)}”<b>${esc(d.a)}</b></div>`).join('')}
      ${(res.faq || []).length ? `<div class="faq"><h2>Perguntas</h2>${res.faq.map((f) => `<details><summary>${esc(f.p)}</summary><p>${esc(f.r)}</p></details>`).join('')}</div>` : ''}
    </section>`
    if (!prin) return
    px('InitiateCheckout', { content_name: porta, value: prin.preco, currency: 'BRL' })
    checkout(prin)
    if (res.contador) { let s = 15 * 60; const c = document.getElementById('cont'); const t = () => { c.textContent = `Preço deste resultado reservado por ${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`; if (s-- > 0) setTimeout(t, 1000) }; t() }
  }

  function checkout(prin) {
    const $ = (s) => document.getElementById(s)
    let metodo = 'pix'
    const msg = (t, e) => { $('msg').textContent = t || ''; $('msg').className = 'msg' + (e ? ' erro' : '') }
    const total = () => prin.preco + [...document.querySelectorAll('.bump input:checked')].reduce((a, b) => a + Number(b.dataset.p), 0)
    const atualiza = () => { $('tot').textContent = brl(total()) }
    document.querySelectorAll('.bump input').forEach((b) => b.onchange = atualiza); atualiza()
    if (Q.sdk_client_id) {
      const liga = () => { try { if (window.Cakto && !sdk) { sdk = new Cakto.CaktoSDK({ client_id: Q.sdk_client_id }); sdk.initAntifraud() } } catch { sdk = null } }
      liga(); setTimeout(liga, 1500)
    }
    document.querySelectorAll('.abas button').forEach((b) => b.onclick = () => { metodo = b.dataset.m; document.querySelectorAll('.abas button').forEach((x) => x.setAttribute('aria-pressed', String(x === b))); $('cartao').hidden = metodo !== 'credit_card'; msg('') })
    const masc = (el, f) => el && el.addEventListener('input', () => { el.value = f(dig(el.value)) })
    masc($('k_cpf'), (d) => d.slice(0, 11).replace(/(\d{3})(\d)/, '$1.$2').replace(/(\d{3})(\d)/, '$1.$2').replace(/(\d{3})(\d{1,2})$/, '$1-$2'))
    masc($('k_whats'), (d) => d.slice(0, 11).replace(/(\d{2})(\d)/, '($1) $2').replace(/(\d{5})(\d{1,4})$/, '$1-$2'))
    masc($('k_cnum'), (d) => d.slice(0, 19).replace(/(\d{4})(?=\d)/g, '$1 '))
    masc($('k_cval'), (d) => d.slice(0, 4).replace(/(\d{2})(\d)/, '$1/$2'))
    masc($('k_ccvv'), (d) => d.slice(0, 4))
    $('copiar').onclick = async () => { try { await navigator.clipboard.writeText($('copia').value); $('copiar').textContent = 'Copiado!' } catch { $('copia').select() } }

    async function esperar(id) {
      for (let k = 0; k < 400; k++) {
        await new Promise((r) => setTimeout(r, k < 3 ? 2500 : 4000))
        try {
          const s = await fetch('/api/funil/status/' + id).then((r) => r.json())
          if (s.pago) { sucesso(); if (s.arquivos && s.arquivos.length) return entregar(s.arquivos) }
          if (s.recusado) { $('v-pix').hidden = true; $('ck').hidden = false; return msg('O pagamento não foi aprovado. Tenta de novo.', true) }
          if (s.erro) return $('ok-txt').textContent = 'Seu pagamento foi aprovado. A entrega atrasou um pouco: ela chega no seu e-mail em alguns minutos.'
        } catch {}
      }
    }
    let pagou = false
    function sucesso() {
      if (pagou) return; pagou = true
      $('ck').hidden = true; $('v-pix').hidden = true; $('v-ok').hidden = false
      px('Purchase', { value: total(), currency: 'BRL', content_name: porta })
      try { sdk && sdk.cleanupAntifraud && sdk.cleanupAntifraud() } catch {}
      $('oferta').scrollIntoView({ behavior: 'smooth' })
    }
    function entregar(arqs) {
      $('ok-txt').textContent = 'Pronto! Baixe agora. Também mandamos no seu e-mail.'
      $('arqs').innerHTML = arqs.map((a) => `<a class="btn" href="${esc(a)}" target="_blank" rel="noopener">Baixar ${esc(decodeURIComponent(a.split('/').pop()))}</a>`).join('')
    }

    $('ck').onsubmit = async (e) => {
      e.preventDefault(); msg('')
      const cliente = { nome: $('k_nome').value.trim(), email: $('k_email').value.trim(), whatsapp: $('k_whats').value, cpf: $('k_cpf').value }
      if (cliente.nome.split(/\s+/).length < 2) return msg('Escreve o nome completo.', true)
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(cliente.email)) return msg('Confere o e-mail.', true)
      if (dig(cliente.whatsapp).length < 10) return msg('Confere o WhatsApp com DDD.', true)
      if (dig(cliente.cpf).length !== 11) return msg('Confere o CPF.', true)
      const itens = [...document.querySelectorAll('.bump input:checked')].map((b) => b.dataset.c)
      const corpo = { lead, itens, metodo, cliente, fingerprint: fp }
      const b = $('pagar'); b.disabled = true; const t0 = b.textContent; b.textContent = 'Processando…'
      try {
        if (metodo === 'credit_card') {
          if (!sdk) throw new Error('O cartão não carregou. Recarrega a página ou paga com Pix.')
          const [mm, aa] = $('k_cval').value.split('/'), n = dig($('k_cnum').value)
          if (n.length < 13 || !mm || !aa || dig($('k_ccvv').value).length < 3) throw new Error('Confere os dados do cartão.')
          const tk = await sdk.createToken({ holderName: $('k_cnome').value.trim() || cliente.nome, cardNumber: n, cvv: dig($('k_ccvv').value), expMonth: mm.padStart(2, '0'), expYear: aa })
          await sdk.completeAntifraudProfile()
          corpo.card_token = tk.cardToken || tk.token || ''; corpo.antifraude = sdk.getAntifraudReference()
        }
        const r = await fetch('/api/funil/pagar', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(corpo) })
        const j = await r.json().catch(() => ({}))
        if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : 'Não deu para concluir o pagamento. Tenta de novo.')
        if (['paid', 'authorized'].includes(j.status)) { sucesso(); return esperar(j.id) }
        if (j.pix) { $('vpix').textContent = j.valor ? 'Valor do Pix: ' + brl(j.valor) : ''; $('qr').innerHTML = j.pix.qr_svg || ''; $('qr').hidden = !j.pix.qr_svg; $('copia').value = j.pix.copia_e_cola; $('ck').hidden = true; $('v-pix').hidden = false; $('oferta').scrollIntoView({ behavior: 'smooth' }); return esperar(j.id) }
        if (['declined', 'refused'].includes(j.status)) throw new Error('O banco não aprovou esse cartão. Tenta outro ou paga com Pix.')
        if (j.id) { msg('Pagamento em análise. Avisamos por e-mail assim que aprovar.'); return esperar(j.id) }
        throw new Error('Não deu para concluir o pagamento. Tenta de novo.')
      } catch (err) { msg(err.message || String(err), true) } finally { b.disabled = false; b.textContent = t0 }
    }
  }
})()
