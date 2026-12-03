// 🛍️ Caçador de promoções — bot separado no Telegram, roda no mesmo Worker.
// Você escreve o produto → menor preço no Google Shopping (várias lojas) + cupons verificados da Cuponomia.
// 🔔 Vigiar: confere 2x por dia e avisa quando o menor preço cai (ou chega no seu alvo).
// KV: compras_bot (token do bot), compras_dono (chat), compras_lista (itens vigiados), cupom:<loja> (cache 6 h).

const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const rs = (v) => "R$ " + Number(v).toLocaleString("pt-BR", { minimumFractionDigits: 2, maximumFractionDigits: 2 }).replace(",00", "");
const semAcento = (s) => String(s).normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
const UA = { "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36",
             "Accept-Language": "pt-BR,pt;q=0.9" };
const txt = (t, s = 200) => new Response(t, { status: s, headers: { "Content-Type": "text/plain; charset=utf-8" } });
const desentidade = (s) => String(s || "").replace(/&nbsp;/g, " ").replace(/&#(\d+);/g, (_, n) => String.fromCharCode(+n)).replace(/&amp;/g, "&").replace(/\s+/g, " ").trim();
const VAZIAS = new Set(["de", "da", "do", "das", "dos", "e", "com", "para", "pra", "a", "o", "em", "no", "na", "kit", "ate", "até"]);
const MAX_LISTA = 10;

// ---------------------------------------------------------------- preços (Google Shopping via SerpAPI)
async function precos(env, q) {
  const p = new URLSearchParams({ engine: "google_shopping", q, gl: "br", hl: "pt-br", location: "Brazil", api_key: env.SERPAPI_KEY });
  const j = await (await fetch(`https://serpapi.com/search.json?${p}`)).json();
  if (j.error) throw new Error(j.error);
  const todos = (j.shopping_results || []).filter((x) => x.extracted_price > 0).map((x) => ({
    titulo: x.title, loja: String(x.source || "").replace(/\.com(\.br)?$/i, ""), preco: x.extracted_price,
    antes: x.extracted_old_price || null, url: x.product_link || x.link, frete: x.delivery || "", nota: x.rating || null,
    token: x.immersive_product_page_token || null, varias: !!x.multiple_sources,
    usado: !!x.second_hand_condition || /enjoei|olx|usado|seminovo|recondicionado|vitrine/i.test(`${x.source} ${x.title} ${x.tag || ""}`) }))
    .filter((x) => !x.usado || /usad|seminov/i.test(q));  // usado só se você pedir
  // relevância: o título precisa ter as palavras que você escreveu (sem isso aparece marca concorrente)
  const norm = (t) => " " + semAcento(t).replace(/(\d+)\s+(gb|tb|mb|l|ml|w|v|kg|g|pol|polegadas|")\b/g, "$1$2").replace(/[^a-z0-9]+/g, " ") + " ";
  const ps = norm(q).trim().split(" ").filter((w) => w && !VAZIAS.has(w));
  const nota = (x) => { const t = norm(x.titulo); return ps.filter((w) => t.includes(` ${w} `) || (w.length > 3 && t.includes(w))).length / (ps.length || 1); };
  // acessório (cesto, capinha, película, peça…) só entra se você pediu acessório
  const ACESS = /\b(cesto|cestos|capa|capas|capinha|pelicula|case|suporte|refil|filtro|tampa|cabo|carregador|adesivo|forma|formas|grelha|peca|pecas|reposicao|compativel|acessorio|acessorios|resistencia|bandeja|protetor|bateria|controle remoto)\b/;
  const qn = norm(q);
  for (let i = todos.length - 1; i >= 0; i--) { const m = norm(todos[i].titulo).match(ACESS); if (m && !qn.includes(` ${m[1]} `)) todos.splice(i, 1); }
  todos.forEach((x) => (x.nota_busca = nota(x)));
  const max = Math.max(0, ...todos.map((x) => x.nota_busca));
  const corte = max >= 1 ? 1 : Math.max(0.6, max);
  const bate = todos.filter((x) => x.nota_busca >= corte);
  const lista = bate.sort((a, b) => a.preco - b.preco);
  return { lista, exato: max >= 1, total: todos.length };
}

// todas as lojas que vendem o MESMO modelo (página do produto no Google): link direto da loja. Gasta 1 busca.
async function lojasDoModelo(env, item) {
  if (!item?.token) return [];
  const p = new URLSearchParams({ engine: "google_immersive_product", page_token: item.token, gl: "br", hl: "pt-br", api_key: env.SERPAPI_KEY });
  const j = await (await fetch(`https://serpapi.com/search.json?${p}`)).json().catch(() => ({}));
  const st = j.product_results?.stores || j.stores || [];
  return st.map((x) => ({ loja: String(x.name || x.source || "").replace(/\.com(\.br)?$/i, ""), titulo: x.title || "", preco: x.extracted_total || x.extracted_price || 0,  // total, não a parcela
    antes: x.extracted_original_price || null, url: x.link, frete: x.shipping || x.delivery || "",
    usado: /usado|seminovo|recondicionado/i.test(JSON.stringify(x.details_and_offers || x.tag || "")) }))
    .filter((x) => x.preco > 0 && x.url && !x.usado).sort((a, b) => a.preco - b.preco);
}

// ---------------------------------------------------------------- cupons (Cuponomia: só os verificados/ativos da loja)
const LOJAS = { "amazon": "amazon", "mercado livre": "mercado-livre", "magalu": "magazine-luiza", "magazine luiza": "magazine-luiza",
  "casas bahia": "casas-bahia", "americanas": "americanas", "shopee": "shopee", "kabum!": "kabum", "kabum": "kabum", "carrefour": "carrefour",
  "ponto": "pontofrio", "pontofrio": "pontofrio", "fast shop": "fast-shop", "aliexpress": "aliexpress", "netshoes": "netshoes", "centauro": "centauro",
  "submarino": "submarino", "extra": "extra", "leroy merlin": "leroy-merlin", "samsung": "samsung", "dell": "dell", "lenovo": "lenovo",
  "nike": "nike", "adidas": "adidas", "zattini": "zattini", "renner": "renner", "c&a": "cea", "riachuelo": "riachuelo", "shein": "shein",
  "temu": "temu", "drogasil": "drogasil", "drogaria sao paulo": "drogaria-sao-paulo", "natura": "natura", "boticario": "boticario",
  "o boticario": "boticario", "sephora": "sephora", "época cosméticos": "epoca-cosmeticos", "petz": "petz", "cobasi": "cobasi", "madeiramadeira": "madeiramadeira",
  "mobly": "mobly", "electrolux": "electrolux", "brastemp": "brastemp", "consul": "consul", "positivo": "positivo", "acer": "acer", "girafa": "girafa" };
const slugLoja = (l) => { const k = semAcento(l).replace(/\.com.*$/, "").trim(); return LOJAS[k] || k.replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, ""); };

async function cupons(env, loja) {
  const slug = slugLoja(loja);
  if (!slug) return [];
  const cache = await env.QV.get("cupom2:" + slug, "json");
  if (cache) return cache;
  let out = [];
  try {
    const r = await fetch(`https://www.cuponomia.com.br/desconto/${slug}`, { headers: { ...UA, Accept: "text/html" } });
    if (r.ok) {
      const h = await r.text();
      const ini = h.indexOf('class="coupon-list valid-coupons');  // só a lista de cupons válidos
      const fim = h.indexOf('class="coupon-list expired', ini);
      const parte = ini < 0 ? "" : h.slice(ini, fim > 0 ? fim : ini + 150000);
      for (const b of parte.split('data-type="code"').slice(1, 25)) {
        const pega = (re) => desentidade((b.match(re) || [])[1]);
        const codigo = pega(/js-itemCode">([^<]*)/);
        if (!codigo || /ative|link|ver cupom/i.test(codigo)) continue;  // "cupom" que é só link de afiliado
        const c = { codigo, desconto: pega(/js-couponSmallText">([^<]*)/), titulo: pega(/js-itemTitle"[^>]*>([^<]*)/),
                    regra: pega(/item-desc">([^<]*)/), verificado: pega(/couponStatus-item">(Verificado[^<]*)/) };
        if (/primeir|1[ªa°o]\s*compra|novos? (clientes?|usu[aá]rios?|cadastros?)|boas[- ]vindas|welcome|first/i.test(`${c.codigo} ${c.titulo} ${c.regra}`)) continue;  // só cupom que você pode usar
        out.push(c);
        if (out.length >= 3) break;
      }
    }
  } catch {}
  await env.QV.put("cupom2:" + slug, JSON.stringify(out), { expirationTtl: 6 * 3600 });
  return out;
}
const linkCupons = (loja) => `https://www.cuponomia.com.br/desconto/${slugLoja(loja)}`;

// ---------------------------------------------------------------- mensagem (mesmo padrão do Xaropinho)
async function texto(env, q, res, completo = false) {
  const { exato } = res;
  let lista = res.lista, modelo = null;
  if (completo && lista[0]) {  // abre o modelo mais barato e pega TODAS as lojas que vendem ele
    const base = lista.find((x) => x.varias) || lista[0];
    const st = await lojasDoModelo(env, base).catch(() => []);
    if (st.length) {
      modelo = base.titulo;
      const outras = lista.filter((x) => !st.some((y) => semAcento(y.loja) === semAcento(x.loja)));
      lista = [...st.map((x) => ({ ...x, titulo: x.titulo || base.titulo })), ...outras].sort((a, b) => a.preco - b.preco);
    }
  }
  if (!lista.length) return `🛍️ <b>${esc(q)}</b>\n<i>Não achei esse produto à venda no Google Shopping. Tente com outras palavras (marca + modelo).</i>`;
  const m = lista[0];
  const lojas = [...new Set(lista.map((x) => x.loja))];
  const L = [`🛍️ <b>${esc(q)}</b>`, `<i>${lista.length} ofertas em ${lojas.length} lojas${exato ? "" : " · sem todas as palavras, mostrando os mais parecidos"}</i>`, "",
    `💚 <b>Menor: <a href="${m.url}">${rs(m.preco)}</a></b> · ${esc(m.loja)}` + (m.antes ? ` <s>${rs(m.antes)}</s>` : ""),
    `      └ ${esc(m.titulo.slice(0, 70))}`];
  const precosOrd = lista.map((x) => x.preco).sort((a, b) => a - b), mediana = precosOrd[Math.floor(precosOrd.length / 2)];
  if (lista.length >= 4 && m.preco < mediana * 0.55) L.push(`⚠️ <i>Bem abaixo das outras lojas (metade de ${rs(mediana)}): confira se a loja é confiável antes de pagar.</i>`);
  const outras = [], vistas = new Set([m.loja]);
  for (const x of lista.slice(1)) { if (outras.length >= 8) break; if (vistas.has(x.loja)) continue; vistas.add(x.loja); outras.push(x); }
  if (outras.length) {
    L.push("", "<b>🏪 Outras lojas</b>");
    for (const x of outras) L.push(`${esc(x.loja)} · <a href="${x.url}">${rs(x.preco)}</a>` + (x.antes ? ` <s>${rs(x.antes)}</s>` : "") + `\n      └ ${esc(x.titulo.slice(0, 60))}`);
  }
  // cupons das 3 lojas mais baratas
  const top = [m, ...outras].slice(0, 3);
  const cs = await Promise.all(top.map((x) => cupons(env, x.loja).catch(() => [])));
  const linhas = [];
  top.forEach((x, i) => {
    for (const c of cs[i].slice(0, 2)) {
      linhas.push(`${esc(x.loja)} · <code>${esc(c.codigo)}</code> · ${esc(c.desconto)}` + (c.verificado ? ` ✅ <i>${esc(c.verificado.toLowerCase())}</i>` : "")
        + (c.regra ? `\n      └ ${esc(c.regra.slice(0, 70))}` : ""));
    }
  });
  L.push("", "<b>🎟️ Cupons</b>");
  if (linhas.length) L.push(...linhas.slice(0, 6));
  else L.push(`<i>Nenhum cupom com código pra essas lojas agora.</i> <a href="${linkCupons(m.loja)}">Ver na Cuponomia</a>`);
  L.push("", "<i>Toque no preço pra abrir · toque no cupom pra copiar · confira o cupom no carrinho</i>");
  return L.join("\n");
}

// ---------------------------------------------------------------- Telegram
async function tg(env, metodo, dados) {
  const bot = await env.QV.get("compras_bot");
  if (!bot) return null;
  const r = await fetch(`https://api.telegram.org/bot${bot}/${metodo}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(dados) });
  const j = await r.json().catch(() => null);
  if (!j?.ok && !/not modified|query is too old/.test(j?.description || "")) await env.QV.put("compras_erro", JSON.stringify({ metodo, erro: j?.description }), { expirationTtl: 604800 });
  return j;
}
const kb = (linhas) => ({ inline_keyboard: linhas.filter((l) => l?.length).map((l) => l.map(([t, v]) =>
  /^https?:/.test(v) ? { text: t, url: v } : { text: t, callback_data: v.slice(0, 64) })) });
async function mostrar(env, chat, msgId, t, botoes) {
  const base = { chat_id: chat, text: t, parse_mode: "HTML", disable_web_page_preview: true, reply_markup: botoes ? kb(botoes) : undefined };
  if (msgId) { const r = await tg(env, "editMessageText", { ...base, message_id: msgId }); if (r?.ok) return r; }
  return tg(env, "sendMessage", base);
}

const lerLista = async (env) => (await env.QV.get("compras_lista", "json")) || [];
const salvarLista = (env, l) => env.QV.put("compras_lista", JSON.stringify(l));
const chaveQ = (q) => semAcento(q).replace(/\s+/g, " ").trim().slice(0, 40);

// "air fryer mondial até 300" → { q, alvo }
function pedido(t) {
  const m = t.match(/^(.*?)\s+(?:ate|até|por|<=?|abaixo de)\s*(?:r\$\s*)?([\d.]+(?:,\d{2})?)\s*$/i);
  if (m) return { q: m[1].trim(), alvo: +m[2].replace(/\./g, "").replace(",", ".") };
  return { q: t.trim(), alvo: null };
}

async function buscar(env, chat, msgId, q, alvo) {
  const r0 = await mostrar(env, chat, msgId, `🔎 Procurando <b>${esc(q)}</b> nas lojas…`);
  msgId = msgId || r0?.result?.message_id;
  let res;
  try { res = await precos(env, q); }
  catch (e) { return mostrar(env, chat, msgId, `⚠️ A busca falhou agora (${esc(String(e.message || e).slice(0, 80))}). Tente de novo em instantes.`, [[["🔁 Tentar de novo", "q|" + q.slice(0, 55)]]]); }
  const lista = await lerLista(env);
  const ja = lista.find((x) => x.k === chaveQ(q));
  if (alvo && ja) { ja.alvo = alvo; await salvarLista(env, lista); }
  const t = await texto(env, q, res, true) + (alvo ? `\n🎯 <i>Alvo: ${rs(alvo)}</i>` : "");
  const b = [[ja ? ["🔔 Já vigiando", "l"] : ["🔔 Avisar se baixar", "v|" + q.slice(0, 55) + (alvo ? "|" + alvo : "")], ["🔁 De novo", "q|" + q.slice(0, 55)]],
             [["📋 Minha lista", "l"]]];
  await mostrar(env, chat, msgId, t, b);
  if (ja && res.lista[0]) { ja.melhor = Math.min(ja.melhor || 9e9, res.lista[0].preco); await salvarLista(env, lista); }
}

async function telaLista(env, chat, msgId) {
  const lista = await lerLista(env);
  const L = ["📋 <b>Minha lista</b>", "<i>Confiro 2x por dia e aviso quando o menor preço cai 5%+ ou chega no alvo.</i>", ""];
  lista.forEach((x, i) => L.push(`${i + 1}. ${esc(x.q)}` + (x.melhor ? ` · menor ${rs(x.melhor)}` : "") + (x.alvo ? ` · 🎯 ${rs(x.alvo)}` : "")));
  if (!lista.length) L.push("Vazia. Busque um produto e toque em 🔔.");
  L.push("", "<i>Pra pôr alvo: escreva</i> <code>produto até 300</code>");
  const b = lista.map((x, i) => [[`🔎 ${i + 1}`, "q|" + x.q.slice(0, 55)], [`🗑 ${i + 1}`, "x|" + i]]);
  return mostrar(env, chat, msgId, L.join("\n"), b.slice(0, 10));
}

async function tratar(env, u) {
  const dono = await env.QV.get("compras_dono");
  const cq = u.callback_query, m = u.message;
  const chat = String((cq?.message || m)?.chat?.id || "");
  if (!chat) return;
  if (!dono) await env.QV.put("compras_dono", chat);  // o primeiro a falar com o bot vira o dono
  else if (dono !== chat) return tg(env, "sendMessage", { chat_id: chat, text: "Este bot é particular. 🙂" });

  if (cq) {
    const v = String(cq.data || ""), msgId = cq.message.message_id;
    await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });
    if (v.startsWith("q|")) return buscar(env, chat, null, v.slice(2), null);
    if (v === "l") return telaLista(env, chat, null);
    if (v.startsWith("v|")) {
      const [, q, alvo] = v.split("|");
      const lista = await lerLista(env);
      if (lista.length >= MAX_LISTA) return tg(env, "sendMessage", { chat_id: chat, text: `A lista já tem ${MAX_LISTA} itens (cada um gasta 2 buscas por dia). Tire um antes.` });
      if (!lista.some((x) => x.k === chaveQ(q))) lista.push({ q, k: chaveQ(q), alvo: alvo ? +alvo : null, desde: new Date().toISOString(), conferido: new Date().toISOString() });
      await salvarLista(env, lista);
      return tg(env, "sendMessage", { chat_id: chat, text: `🔔 Vigiando <b>${esc(q)}</b>. Te aviso quando baixar.`, parse_mode: "HTML", reply_markup: kb([[["📋 Minha lista", "l"]]]) });
    }
    if (v.startsWith("x|")) {
      const lista = await lerLista(env);
      lista.splice(+v.slice(2), 1);
      await salvarLista(env, lista);
      return telaLista(env, chat, msgId);
    }
    return;
  }
  const t = String(m?.text || "").trim();
  if (!t) return;
  if (/^\/(start|ajuda|help)/i.test(t))
    return mostrar(env, chat, null, "🛍️ <b>Caçador de promoções</b>\n\nEscreva o produto, tipo:\n<code>air fryer mondial</code>\n<code>iphone 15 128gb</code>\n<code>tênis nike pegasus 41</code>\n\nEu mostro o menor preço em várias lojas e os cupons válidos. Toque em 🔔 pra eu vigiar e avisar quando baixar.\n\nCom alvo: <code>air fryer mondial até 300</code>", [[["📋 Minha lista", "l"]]]);
  if (/^\/lista/i.test(t)) return telaLista(env, chat, null);
  const { q, alvo } = pedido(t.replace(/^\/buscar\s*/i, ""));
  if (q.length < 3) return mostrar(env, chat, null, "Escreva o nome do produto (marca + modelo ajuda).");
  return buscar(env, chat, null, q, alvo);
}

// ---------------------------------------------------------------- vigia (no cron de 15 em 15 min, 2 itens por vez)
export async function comprasCron(env) {
  const dono = await env.QV.get("compras_dono");
  if (!dono || !env.SERPAPI_KEY) return;
  const lista = await lerLista(env);
  const agora = Date.now();
  const vencidos = lista.filter((x) => agora - Date.parse(x.conferido || 0) > 12 * 3600e3).slice(0, 2);
  for (const x of vencidos) {
    x.conferido = new Date().toISOString();
    let res;
    try { res = await precos(env, x.q); } catch { continue; }
    const m = res.lista[0];
    if (!m) continue;
    const antes = x.melhor;
    const motivos = [];
    if (x.alvo && m.preco <= x.alvo && !(antes && antes <= x.alvo)) motivos.push(`🎯 Chegou no seu alvo de ${rs(x.alvo)}`);
    if (antes && m.preco <= antes * 0.95) motivos.push(`📉 Caiu ${Math.round((1 - m.preco / antes) * 100)}% (era ${rs(antes)})`);
    x.melhor = antes ? Math.min(antes, m.preco) : m.preco;
    if (antes && m.preco > antes) x.melhor = m.preco;  // subiu: a referência acompanha, pra avisar a próxima queda
    if (motivos.length) {
      const t = motivos.join("\n") + "\n\n" + (await texto(env, x.q, res));
      await tg(env, "sendMessage", { chat_id: dono, text: t, parse_mode: "HTML", disable_web_page_preview: true,
        reply_markup: kb([[["🔁 Ver de novo", "q|" + x.q.slice(0, 55)], ["📋 Minha lista", "l"]]]) });
    }
  }
  if (vencidos.length) await salvarLista(env, lista);
}

// ---------------------------------------------------------------- rotas HTTP
export async function comprasFetch(req, env, ctx, url) {
  if (url.pathname === "/compras/telegram" && req.method === "POST") {
    if (req.headers.get("X-Telegram-Bot-Api-Secret-Token") !== (await env.QV.get("compras_segredo"))) return txt("não", 403);
    const u = await req.json().catch(() => ({}));
    ctx.waitUntil(tratar(env, u).catch((e) => env.QV.put("compras_erro", String(e.stack || e).slice(0, 500))));
    return txt("ok");
  }
  if (url.pathname === "/compras/ligar") {  // liga o webhook do bot (usa o token guardado no cofre)
    const bot = await env.QV.get("compras_bot");
    if (!bot) return txt("Falta o token do bot.", 400);
    let seg = await env.QV.get("compras_segredo");
    if (!seg) { seg = crypto.randomUUID().replace(/-/g, ""); await env.QV.put("compras_segredo", seg); }
    const r = await fetch(`https://api.telegram.org/bot${bot}/setWebhook`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: `${url.origin}/compras/telegram`, secret_token: seg, allowed_updates: ["message", "callback_query"] }) });
    await fetch(`https://api.telegram.org/bot${bot}/setMyCommands`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ commands: [{ command: "lista", description: "Produtos que estou vigiando" }, { command: "ajuda", description: "Como usar" }] }) });
    return txt(JSON.stringify(await r.json()));
  }
  if (url.pathname === "/compras/previa") {  // prévia protegida (teste)
    if (url.searchParams.get("k") !== (await env.QV.get("sim_token"))) return txt("não", 403);
    const q = url.searchParams.get("q") || "air fryer mondial";
    if (url.searchParams.has("cru")) {
      const r = await precos(env, q), base = r.lista.find((x) => x.varias) || r.lista[0];
      const p = new URLSearchParams({ engine: "google_immersive_product", page_token: base.token, gl: "br", hl: "pt-br", api_key: env.SERPAPI_KEY });
      const j = await (await fetch(`https://serpapi.com/search.json?${p}`)).json();
      return txt(JSON.stringify((j.product_results?.stores || []).slice(0, 4), null, 1));
    }
    return txt((await texto(env, q, await precos(env, q), true)).replace(/<[^>]+>/g, ""));
  }
  return null;
}
