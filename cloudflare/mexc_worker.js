/**
 * MEXC Spot RSI bot - Cloudflare Worker controller.
 * One Cron Trigger: * * * * *
 * KV binding: BOT_STATE
 * Secrets: MEXC_API_KEY, MEXC_API_SECRET, TELEGRAM_BOT_TOKEN,
 *          TELEGRAM_CHAT_ID, INGRESS_SECRET
 * Plain variable: LIVE_TRADING_ENABLED (false until MEXC approval)
 *
 * No withdrawal/transfer API is present. Real order placement uses POST /api/v3/order.
 */
const BASE = "https://api.mexc.com";
const CFG = {
  minVolume: 500000,
  initialBuy: 2.0,
  dcaBuy: 2.0,
  dcaTrigger: 0.05,
  stopLoss: 0.07,
  takeProfit: 0.10,
  requiredTimeframes: 2,
  confluenceMinutes: 180,
  reserveUSDT: 0.10,
  fallbackTakerFee: 0.0008,
  reportTimezone: "Europe/Istanbul"
};

const json = (data, status = 200) => new Response(JSON.stringify(data), {
  status, headers: { "content-type": "application/json; charset=utf-8" }
});
const num = (v, d = 0) => {
  const n = Number(v);
  return Number.isFinite(n) ? n : d;
};
const defaultState = () => ({
  version: 1, halted: false, haltReason: null, position: null,
  pendingOrder: null, events: [], usedEntrySignals: [], lastDailyReportDate: null,
  lastErrorNoticeAt: 0, createdAt: new Date().toISOString()
});

async function readState(env) {
  return (await env.BOT_STATE.get("bot_state_v1", "json")) || defaultState();
}
async function saveState(env, state) {
  await env.BOT_STATE.put("bot_state_v1", JSON.stringify(state));
}
async function readSignals(env) {
  return (await env.BOT_STATE.get("signals_v1", "json")) || [];
}

async function telegram(env, text) {
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) {
    console.log("Telegram secret eksik; bildirim gönderilmedi.");
    return false;
  }
  const response = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: env.TELEGRAM_CHAT_ID, text, disable_web_page_preview: true })
  });
  if (!response.ok) throw new Error(`Telegram HTTP ${response.status}: ${await response.text()}`);
  const result = await response.json();
  return result.ok === true;
}

function paramsString(params) {
  const p = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value !== undefined && value !== null) p.append(key, String(value));
  }
  return p.toString();
}

async function hmacSha256Hex(secret, message) {
  const key = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]
  );
  const signature = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(message));
  return [...new Uint8Array(signature)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function mexcPublic(path, params = {}) {
  const query = paramsString(params);
  const response = await fetch(`${BASE}${path}${query ? `?${query}` : ""}`);
  const text = await response.text();
  if (!response.ok) throw new Error(`MEXC public HTTP ${response.status}: ${text.slice(0, 400)}`);
  const data = text ? JSON.parse(text) : {};
  if (data && typeof data === "object" && data.code !== undefined && ![0, "0", 200, "200"].includes(data.code)) {
    throw new Error(`MEXC public API error: ${text.slice(0, 400)}`);
  }
  return data;
}

async function mexcSigned(env, method, path, params = {}) {
  if (!env.MEXC_API_KEY || !env.MEXC_API_SECRET) throw new Error("MEXC API secrets tanımlı değil.");
  const ordered = { ...params, recvWindow: 5000, timestamp: Date.now() };
  const raw = paramsString(ordered);
  const signature = await hmacSha256Hex(env.MEXC_API_SECRET, raw);
  const url = `${BASE}${path}?${raw}&signature=${signature}`;
  const response = await fetch(url, {
    method,
    headers: { "X-MEXC-APIKEY": env.MEXC_API_KEY, "content-type": "application/json" }
  });
  const text = await response.text();
  let data;
  try { data = text ? JSON.parse(text) : {}; } catch { data = { raw: text }; }
  if (!response.ok) throw new Error(`MEXC HTTP ${response.status}: ${text.slice(0, 500)}`);
  if (data && typeof data === "object" && data.code !== undefined && ![0, "0", 200, "200"].includes(data.code)) {
    throw new Error(`MEXC API error: ${text.slice(0, 500)}`);
  }
  return data;
}

async function getTicker(symbol) {
  const data = await mexcPublic("/api/v3/ticker/price", { symbol });
  const price = Array.isArray(data) ? data[0]?.price : data?.price;
  const value = num(price);
  if (!(value > 0)) throw new Error(`Fiyat alınamadı: ${symbol}`);
  return value;
}

async function accountInfo(env) {
  return mexcSigned(env, "GET", "/api/v3/account", {});
}

function freeBalance(account, asset) {
  const item = (account.balances || []).find((x) => x.asset === asset);
  return num(item?.free);
}

async function symbolInfo(symbol) {
  const data = await mexcPublic("/api/v3/exchangeInfo", { symbol });
  const list = data.symbols || [];
  const info = list.find((x) => x.symbol === symbol);
  if (!info) throw new Error(`İşlem çifti bulunamadı: ${symbol}`);
  if (info.isSpotTradingAllowed === false) throw new Error(`${symbol} Spot işlemi kapalı.`);
  const filters = info.filters || [];
  let step = num(info.baseSizePrecision);
  const lot = filters.find((x) => String(x.filterType).toUpperCase() === "LOT_SIZE");
  if (lot?.stepSize) step = num(lot.stepSize, step);
  if (!(step > 0)) step = 10 ** (-Math.max(0, num(info.baseAssetPrecision, 8)));
  let minNotional = 1;
  const notional = filters.find((x) => ["MIN_NOTIONAL", "NOTIONAL"].includes(String(x.filterType).toUpperCase()));
  if (notional) minNotional = Math.max(minNotional, num(notional.minNotional));
  return { ...info, stepSize: step, minNotional };
}

function floorToStep(quantity, step) {
  if (!(step > 0)) return 0;
  const units = Math.floor((quantity + step * 1e-9) / step);
  return Number((units * step).toPrecision(15));
}

async function queryOrder(env, symbol, clientId) {
  return mexcSigned(env, "GET", "/api/v3/order", { symbol, origClientOrderId: clientId });
}

async function settleOrder(env, symbol, clientId, initialResponse) {
  let order = initialResponse;
  for (let i = 0; i < 8; i++) {
    if (!order?.orderId) order = await queryOrder(env, symbol, clientId);
    else order = await mexcSigned(env, "GET", "/api/v3/order", { symbol, orderId: order.orderId });
    const status = String(order.status || "").toUpperCase();
    if (["FILLED", "PARTIALLY_FILLED", "CANCELED", "EXPIRED", "REJECTED"].includes(status)) break;
    await new Promise((resolve) => setTimeout(resolve, 400));
  }
  if (!order?.orderId) throw new Error(`Emir client ID ile bulunamadı: ${clientId}`);
  const status = String(order.status || "").toUpperCase();
  if (!["FILLED", "PARTIALLY_FILLED"].includes(status)) {
    if (["CANCELED", "EXPIRED", "REJECTED"].includes(status)) return { order, trades: [] };
    throw new Error(`Emir dolumu kesinleşmedi (${status || "bilinmiyor"}); manuel kontrol gerekiyor.`);
  }
  const trades = await mexcSigned(env, "GET", "/api/v3/myTrades", { symbol, orderId: order.orderId, limit: 100 });
  return { order, trades: Array.isArray(trades) ? trades : [] };
}

function summarizeFills(trades, order, symbol, side) {
  const base = symbol.endsWith("USDT") ? symbol.slice(0, -4) : "";
  let quote = 0, grossQty = 0, baseCommission = 0, usdtCommission = 0, otherCommission = 0;
  for (const t of trades) {
    const qty = num(t.qty), quoteQty = num(t.quoteQty, qty * num(t.price));
    quote += quoteQty;
    grossQty += qty;
    const commission = num(t.commission);
    if (t.commissionAsset === "USDT") usdtCommission += commission;
    else if (t.commissionAsset === base) baseCommission += commission;
    else if (commission > 0) otherCommission += commission;
  }
  if (grossQty <= 0) grossQty = num(order.executedQty);
  if (quote <= 0) quote = num(order.cummulativeQuoteQty || order.cumulativeQuoteQty);
  const feeEstimate = quote * CFG.fallbackTakerFee;
  const commissionUSDT = usdtCommission + (otherCommission > 0 || trades.length === 0 ? feeEstimate : 0);
  return {
    grossQty,
    netQty: Math.max(0, grossQty - (side === "BUY" ? baseCommission : 0)),
    quote,
    commissionUSDT,
    baseCommission
  };
}

function newClientId(side) {
  // MEXC client order ID: short, unique and letters/numbers only.
  return `MR${side === "BUY" ? "B" : "S"}${Date.now()}${Math.floor(Math.random() * 900 + 100)}`;
}

async function placeOrderOnce(env, state, symbol, side, params) {
  if (state.pendingOrder) throw new Error("Önceki emir sonucu bekleniyor; yeni emir engellendi.");
  const clientId = newClientId(side);
  state.pendingOrder = { symbol, side, clientId, createdAt: new Date().toISOString() };
  await saveState(env, state);
  let result = null;
  try {
    result = await mexcSigned(env, "POST", "/api/v3/order", {
      symbol, side, type: "MARKET", newClientOrderId: clientId, ...params
    });
  } catch (postError) {
    // A timed-out POST may nevertheless have reached the exchange. Look up the
    // client order ID. Never submit the same order a second time.
    try {
      result = await queryOrder(env, symbol, clientId);
      if (!result?.orderId) throw new Error("Emir borsada bulunamadı.");
    } catch (lookupError) {
      state.halted = true;
      state.haltReason = `Emir sonucu belirsiz. Yeniden gönderim kapatıldı. ${String(lookupError.message || lookupError)}`;
      await saveState(env, state);
      await telegram(env, `🚨 MEXC BOT GÜVENLİK DURUŞU\n${symbol} ${side} emrinin sonucu doğrulanamadı. Yinelenen emir gönderilmeyecek. MEXC emir geçmişini kontrol edin.`);
      throw new Error(state.haltReason);
    }
  }
  const settled = await settleOrder(env, symbol, clientId, result);
  state.pendingOrder = null;
  if (!settled.trades.length) {
    await saveState(env, state);
    throw new Error(`${symbol} ${side} emri dolmadı; yeni emir gönderilmedi.`);
  }
  const fill = summarizeFills(settled.trades, settled.order, symbol, side);
  await saveState(env, state);
  return { order: settled.order, fill, clientId };
}

async function buyPosition(env, state, symbol, amount, reason) {
  if (state.position && state.position.symbol !== symbol) throw new Error("Tek coin kuralı: ikinci coin alımı engellendi.");
  const info = await symbolInfo(symbol);
  if (amount < info.minNotional) throw new Error(`${symbol} minimum alış tutarı ${info.minNotional} USDT; ${amount} USDT emir atlandı.`);
  const account = await accountInfo(env);
  if (account.canTrade !== true) throw new Error("MEXC account.canTrade=true değil; API işlem izni yok.");
  const usdtFree = freeBalance(account, "USDT");
  if (usdtFree < amount + CFG.reserveUSDT) throw new Error(`Yetersiz serbest USDT: ${usdtFree.toFixed(4)}; gereken yaklaşık ${(amount + CFG.reserveUSDT).toFixed(4)}.`);

  const { order, fill } = await placeOrderOnce(env, state, symbol, "BUY", { quoteOrderQty: amount });
  const avgPrice = fill.quote / Math.max(fill.grossQty, 1e-18);
  if (!(fill.netQty > 0 && fill.quote > 0 && avgPrice > 0)) throw new Error("Alış dolum bilgisi geçersiz; bot durdurulmalı.");
  const cost = fill.quote + fill.commissionUSDT;
  if (!state.position) {
    state.position = {
      symbol, baseAsset: info.baseAsset, quantity: fill.netQty, costUSDT: cost,
      firstEntryPrice: avgPrice, averagePrice: cost / fill.netQty,
      dcaDone: false, stepSize: info.stepSize,
      takerFeeRate: CFG.fallbackTakerFee, openedAt: new Date().toISOString(),
      lastPrice: avgPrice
    };
  } else {
    const p = state.position;
    p.quantity += fill.netQty;
    p.costUSDT += cost;
    p.averagePrice = p.costUSDT / p.quantity;
    p.dcaDone = true;
  }
  state.events = (state.events || []).concat([{
    time: new Date().toISOString(), type: "BUY", reason, symbol,
    quoteUSDT: fill.quote, quantity: fill.netQty, price: avgPrice,
    feeUSDT: fill.commissionUSDT, orderId: String(order.orderId || "")
  }]).slice(-3000);
  await saveState(env, state);
  await telegram(env, `🟢 MEXC SPOT GERÇEK ALIŞ\nCoin: ${symbol}\nTür: ${reason}\nHarcanan: ${fill.quote.toFixed(5)} USDT\nAlınan net miktar: ${fill.netQty}\nDolum fiyatı: ${avgPrice}\nYeni ortalama maliyet: ${state.position.averagePrice}\nEmir ID: ${order.orderId || "-"}`);
}

async function sellPosition(env, state, reason, price) {
  const p = state.position;
  if (!p) return;
  const account = await accountInfo(env);
  if (account.canTrade !== true) throw new Error("MEXC hesabı işlem yapabilir durumda değil.");
  const freeBase = freeBalance(account, p.baseAsset);
  const sellable = Math.min(num(p.quantity), freeBase);
  const qty = floorToStep(sellable, num(p.stepSize));
  if (!(qty > 0)) throw new Error(`${p.baseAsset} satılabilir miktarı sıfır; manuel kontrol gerekiyor.`);
  const { order, fill } = await placeOrderOnce(env, state, p.symbol, "SELL", { quantity: String(qty) });
  const soldGross = Math.min(fill.grossQty, qty);
  const soldNet = Math.min(num(p.quantity), soldGross + fill.baseCommission);
  const fraction = soldNet / Math.max(num(p.quantity), 1e-18);
  const allocatedCost = num(p.costUSDT) * fraction;
  const netProceeds = Math.max(0, fill.quote - fill.commissionUSDT);
  const realized = netProceeds - allocatedCost;
  const remainingQty = Math.max(0, num(p.quantity) - soldNet);
  state.events = (state.events || []).concat([{
    time: new Date().toISOString(), type: "SELL", reason, symbol: p.symbol,
    quoteUSDT: fill.quote, quantity: soldNet, price: fill.quote / Math.max(soldGross, 1e-18),
    costUSDT: allocatedCost, proceedsUSDT: netProceeds, realizedPnlUSDT: realized,
    realizedPnlPct: allocatedCost > 0 ? realized / allocatedCost * 100 : 0,
    feeUSDT: fill.commissionUSDT, orderId: String(order.orderId || "")
  }]).slice(-3000);
  if (remainingQty > Math.max(num(p.quantity) * 1e-7, 1e-12)) {
    p.quantity = remainingQty;
    p.costUSDT = Math.max(0, num(p.costUSDT) - allocatedCost);
    p.averagePrice = p.quantity > 0 ? p.costUSDT / p.quantity : 0;
    state.position = p;
    await saveState(env, state);
    await telegram(env, `⚠️ MEXC SPOT KISMİ SATIŞ\n${p.symbol}\nKapanan miktar: ${soldNet}\nKalan: ${remainingQty}\nGerçekleşmiş net K/Z (tahmini): ${realized.toFixed(6)} USDT`);
    return;
  }
  state.position = null;
  await saveState(env, state);
  const emoji = reason === "STOP_LOSS" ? "🛑" : reason === "TAKE_PROFIT" ? "🎯" : "🔻";
  await telegram(env, `${emoji} MEXC SPOT GERÇEK SATIŞ\nCoin: ${p.symbol}\nNeden: ${reason}\nSatış tutarı: ${fill.quote.toFixed(5)} USDT\nGerçekleşmiş net K/Z (tahmini): ${realized.toFixed(6)} USDT (${allocatedCost > 0 ? (realized / allocatedCost * 100).toFixed(2) : "0.00"}%)\nAçık bot pozisyonu: Yok`);
}

function activeSignals(signals, symbol, direction, now) {
  return signals.filter((s) => s.symbol === symbol && s.direction === direction &&
    now - num(s.detected_at_ms, num(s.pivot_ms)) <= CFG.confluenceMinutes * 60_000 &&
    now >= num(s.detected_at_ms, num(s.pivot_ms)));
}

function confluenceByTimeframe(matches) {
  return [...new Set(matches.map((x) => x.timeframe))].length;
}

async function monitorPosition(env, state, signals, now) {
  const p = state.position;
  if (!p) return false;
  const price = await getTicker(p.symbol);
  p.lastPrice = price;
  const cost = num(p.costUSDT);
  const grossValue = num(p.quantity) * price;
  const exitFee = grossValue * num(p.takerFeeRate, CFG.fallbackTakerFee);
  const netValue = grossValue - exitFee;
  const pnl = netValue - cost;
  const pnlPct = cost > 0 ? pnl / cost : 0;
  if (pnlPct <= -CFG.stopLoss) {
    await sellPosition(env, state, "STOP_LOSS", price);
    return true;
  }
  if (pnlPct >= CFG.takeProfit) {
    await sellPosition(env, state, "TAKE_PROFIT", price);
    return true;
  }
  if (!p.dcaDone && price <= num(p.firstEntryPrice) * (1 - CFG.dcaTrigger)) {
    const market = await symbolInfo(p.symbol);
    if (CFG.dcaBuy < market.minNotional) {
      p.dcaDone = true;
      p.dcaSkippedReason = `Paritenin minimum emri ${market.minNotional} USDT, DCA tutarı ${CFG.dcaBuy} USDT.`;
      await saveState(env, state);
      await telegram(env, `⚠️ ${p.symbol} DCA atlandı. Minimum emir ${market.minNotional} USDT, ayarlı DCA ${CFG.dcaBuy} USDT. Stop/kâr takibi sürüyor.`);
      return true;
    }
    const account = await accountInfo(env);
    if (freeBalance(account, "USDT") >= CFG.dcaBuy + CFG.reserveUSDT) {
      p.dcaDone = true;
      await saveState(env, state);
      await buyPosition(env, state, p.symbol, CFG.dcaBuy, "DCA");
      return true;
    }
    p.dcaDone = true; // Do not repeat a DCA attempt every minute when funds are insufficient.
    p.dcaSkippedReason = "DCA anında yeterli serbest USDT yoktu.";
    await saveState(env, state);
    await telegram(env, `⚠️ ${p.symbol} DCA seviyesi görüldü ancak yeterli serbest USDT yok. DCA atlandı; stop/kâr takibi sürüyor.`);
    return true;
  }
  const bearish = activeSignals(signals, p.symbol, "bearish", now);
  const activeBearish = bearish.filter((s) => ["SHOOTING_STAR", "BEARISH_ENGULFING"].includes(s.pattern) &&
    now >= num(s.next_candle_open_ms) && now < num(s.trigger_expiry_ms) && price <= num(s.trigger_price, Infinity));
  if (confluenceByTimeframe(bearish) >= CFG.requiredTimeframes && activeBearish.length > 0) {
    await sellPosition(env, state, "BEARISH_RSI_REVERSAL", price);
    return true;
  }
  return false;
}

async function tryEntry(env, state, signals, now) {
  if (state.position || state.halted || !signals.length) return false;
  const symbols = [...new Set(signals.filter((s) => s.direction === "bullish").map((s) => s.symbol))];
  const candidates = [];
  for (const symbol of symbols) {
    const matches = activeSignals(signals, symbol, "bullish", now);
    if (confluenceByTimeframe(matches) < CFG.requiredTimeframes) continue;
    const active = matches.filter((s) => s.pattern === "HAMMER" && now >= num(s.next_candle_open_ms) &&
      now < num(s.trigger_expiry_ms));
    if (!active.length) continue;
    const price = await getTicker(symbol);
    if (!active.some((s) => price >= num(s.trigger_price, Infinity))) continue;
    const signalIds = matches.map((x) => x.signal_id).sort();
    const signature = signalIds.join("||");
    if ((state.usedEntrySignals || []).includes(signature)) continue;
    const score = confluenceByTimeframe(matches) * 1000 + matches.reduce((a, x) => a + Math.abs(num(x.rsi_change)), 0)
      + Math.log10(Math.max(1, num(matches[0].quote_volume_usdt)));
    candidates.push({ symbol, score, price, signalIds, signature });
  }
  candidates.sort((a, b) => b.score - a.score);
  if (!candidates.length) return false;
  state.usedEntrySignals = (state.usedEntrySignals || []).concat([candidates[0].signature]).slice(-500);
  await saveState(env, state);
  await buyPosition(env, state, candidates[0].symbol, CFG.initialBuy, "INITIAL");
  return true;
}

function istanbulClock() {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: CFG.reportTimezone, year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23"
  }).formatToParts(new Date());
  return Object.fromEntries(parts.map((x) => [x.type, x.value]));
}

async function dailyReport(env, state) {
  const c = istanbulClock();
  if (c.hour !== "19" || state.lastDailyReportDate === c.year + "-" + c.month + "-" + c.day) return;
  const date = `${c.year}-${c.month}-${c.day}`;
  const events = (state.events || []).filter((e) => {
    if (!e.time) return false;
    const parts = new Intl.DateTimeFormat("en-CA", { timeZone: CFG.reportTimezone,
      year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date(e.time));
    const local = Object.fromEntries(parts.map((x) => [x.type, x.value]));
    return `${local.year}-${local.month}-${local.day}` === date;
  });
  const buys = events.filter((e) => e.type === "BUY");
  const sells = events.filter((e) => e.type === "SELL");
  const realized = sells.reduce((a, e) => a + num(e.realizedPnlUSDT), 0);
  let usdt = null;
  let unreal = 0;
  let openInfo = "Açık bot pozisyonu: Yok";
  if (env.MEXC_API_KEY && env.MEXC_API_SECRET) {
    try {
      const account = await accountInfo(env);
      usdt = freeBalance(account, "USDT");
      if (state.position) {
        const price = await getTicker(state.position.symbol);
        const pos = state.position;
        const netValue = num(pos.quantity) * price * (1 - num(pos.takerFeeRate, CFG.fallbackTakerFee));
        unreal = netValue - num(pos.costUSDT);
        openInfo = `Açık coin: ${pos.symbol}\nMiktar: ${pos.quantity}\nOrtalama maliyet: ${pos.averagePrice}\nSon fiyat: ${price}\nAçık net K/Z (tahmini): ${unreal.toFixed(6)} USDT\nDCA: ${pos.dcaDone ? "Yapıldı" : "Bekliyor"}`;
      }
    } catch (e) { openInfo = `Bakiye/pozisyon bilgisi alınamadı: ${String(e.message || e)}`; }
  } else if (state.position) {
    openInfo = `Açık coin: ${state.position.symbol}\nPozisyon fiyatı için MEXC API anahtarı henüz bağlı değil.`;
  }
  const lines = [
    "📊 MEXC SPOT GÜNLÜK BOT RAPORU",
    `Tarih: ${date} 19:00 (Türkiye)`,
    `Alış işlemi: ${buys.length} | Harcanan: ${buys.reduce((a, e) => a + num(e.quoteUSDT), 0).toFixed(4)} USDT`,
    `Satış işlemi: ${sells.length} | Satış tutarı: ${sells.reduce((a, e) => a + num(e.quoteUSDT), 0).toFixed(4)} USDT`,
    `Gerçekleşmiş net K/Z (tahmini): ${realized.toFixed(6)} USDT`,
    `Açık pozisyon net K/Z (tahmini): ${unreal.toFixed(6)} USDT`,
    `Kullanılabilir USDT: ${usdt === null ? "API bağlı değil" : usdt.toFixed(5)}`,
    openInfo,
    "Not: Ücret dönüşümleri ve açık pozisyon K/Z hesabı tahmin içerebilir."
  ];
  const sent = await telegram(env, lines.join("\n"));
  if (sent) {
    state.lastDailyReportDate = date;
    await saveState(env, state);
  }
}

async function handleSignals(request, env) {
  if (!env.INGRESS_SECRET || request.headers.get("X-Scanner-Secret") !== env.INGRESS_SECRET) {
    return json({ error: "unauthorized" }, 401);
  }
  let payload;
  try { payload = await request.json(); } catch { return json({ error: "invalid_json" }, 400); }
  if (!Array.isArray(payload.signals)) return json({ error: "signals_must_be_array" }, 400);
  const current = await readSignals(env);
  const map = new Map(current.map((s) => [s.signal_id, s]));
  const accepted = [];
  for (const s of payload.signals.slice(0, 1000)) {
    if (!s || typeof s.symbol !== "string" || !s.symbol.endsWith("USDT") ||
        !["bullish", "bearish"].includes(s.direction) ||
        !["5m", "15m", "30m", "1h"].includes(s.timeframe) ||
        !Number.isFinite(Number(s.trigger_price)) || !Number.isFinite(Number(s.trigger_expiry_ms)) ||
        typeof s.signal_id !== "string") continue;
    if (!map.has(s.signal_id)) accepted.push(s);
    map.set(s.signal_id, s);
  }
  const cutoff = Date.now() - CFG.confluenceMinutes * 60_000;
  const merged = [...map.values()].filter((s) => num(s.detected_at_ms, num(s.pivot_ms)) >= cutoff).slice(-500);
  if (accepted.length > 0) {
    await env.BOT_STATE.put("signals_v1", JSON.stringify(merged), { expirationTtl: 86400 });
  }
  if (accepted.length) {
    const first = accepted[0];
    const msg = `🔎 MEXC RSI SİNYALİ\nCoin: ${first.symbol}\nYön: ${first.direction}\nZaman dilimi: ${first.timeframe}\nMum: ${first.pattern}\nRSI farkı: ${num(first.rsi_change).toFixed(2)}\nHenüz emir gönderilmedi; diğer zaman dilimi onayı ve sonraki mum kırılımı izleniyor.`;
    await telegram(env, msg);
  }
  return json({ ok: true, accepted: accepted.length, stored: merged.length, eligible_count: num(payload.eligible_count) });
}

async function runScheduled(env) {
  const state = await readState(env);
  if (state.pendingOrder) {
    state.halted = true;
    state.haltReason = "Önceki çalıştırmadan bekleyen emir kaydı var. Yinelenen emir riskine karşı bot durduruldu.";
    await saveState(env, state);
    await telegram(env, `🚨 MEXC BOT DURDURULDU\n${state.haltReason}\nMEXC emir geçmişini kontrol edin.`);
    return;
  }
  if (state.halted) return;
  const signals = await readSignals(env);
  if (env.LIVE_TRADING_ENABLED === "true") {
    if (!env.MEXC_API_KEY || !env.MEXC_API_SECRET) throw new Error("Canlı mod açık fakat MEXC API secrets eksik.");
    const now = Date.now();
    if (state.position) await monitorPosition(env, state, signals, now);
    else await tryEntry(env, state, signals, now);
  }
  await dailyReport(env, state);
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      return json({ ok: true, service: "mexc-spot-rsi-controller", live_trading_enabled: env.LIVE_TRADING_ENABLED === "true" });
    }
    if (request.method === "POST" && url.pathname === "/signals") {
      try { return await handleSignals(request, env); }
      catch (e) { console.error(e); return json({ error: String(e.message || e) }, 500); }
    }
    if (request.method === "GET" && url.pathname === "/status") {
      const secret = request.headers.get("X-Scanner-Secret");
      if (!env.INGRESS_SECRET || secret !== env.INGRESS_SECRET) return json({ error: "unauthorized" }, 401);
      const state = await readState(env);
      return json({ ok: true, live: env.LIVE_TRADING_ENABLED === "true", halted: state.halted,
        halt_reason: state.haltReason, position: state.position ? { symbol: state.position.symbol,
        quantity: state.position.quantity, average_price: state.position.averagePrice, dca_done: state.position.dcaDone } : null });
    }
    return json({ error: "not_found" }, 404);
  },
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(runScheduled(env).catch(async (e) => {
      console.error("Scheduled MEXC bot error", e);
      try { await telegram(env, `⚠️ MEXC BOT HATASI\n${String(e.message || e).slice(0, 700)}\nCanlı emir kontrolü aksıyor olabilir.`); } catch (notifyErr) { console.error(notifyErr); }
    }));
  }
};
