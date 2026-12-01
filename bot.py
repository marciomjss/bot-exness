import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from tickerall import Tickerall
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

load_dotenv()

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
logger = logging.getLogger(_name_)

# Configurações (virão das variáveis de ambiente)
TICKERALL_API_KEY = os.getenv("TICKERALL_API_KEY")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ALLOWED_CHAT_ID = int(os.getenv("TELEGRAM_CHAT_ID", "0"))

SYMBOL = os.getenv("SYMBOL", "XAUUSDm")  # Padrão para Ouro na Exness MT5
TIMEFRAME = os.getenv("TIMEFRAME", "15m")
LOT_SIZE = float(os.getenv("LOT_SIZE", "0.01"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "0.01"))
MAX_DAILY_TRADES = int(os.getenv("MAX_DAILY_TRADES", "5"))

STATE_FILE = Path("estado_bot.json")
LOCK = asyncio.Lock()

TIMEFRAMES_VALIDOS = {"1m", "5m", "15m", "30m", "1h", "4h", "1d"}

PADROES_PADRAO = {
    "martelo": True, "estrela_cadente": True, "tres_soldados": True,
    "tres_corvos": True, "marubozu_alta": True, "marubozu_baixa": True,
    "engolfo_alta": True, "engolfo_baixa": True,
}

class ExnessTickerClient:
    def _init_(self):
        self.client = Tickerall(api_key=TICKERALL_API_KEY)
        self.session = self.client.sessions.get_active() # Pega a sessão que você conectou no site
        if not self.session:
            raise Exception("Nenhuma sessão ativa encontrada no TickerAll.")
        self.account_id = self.session.account_id

    async def get_candles(self, symbol, timeframe, limit=30):
        # O TickerAll usa to_thread porque a lib é síncrona
        bars = await asyncio.to_thread(
            self.client.candles.get,
            self.account_id, symbol=symbol, timeframe=timeframe, count=limit
        )
        # Converte para o formato [timestamp, open, high, low, close, volume]
        return [[b.time, b.open, b.high, b.low, b.close, b.volume] for b in bars]

    async def get_ticker(self, symbol):
        # Pega o preço do candle mais recente
        bars = await self.get_candles(symbol, TIMEFRAME, 1)
        return {"last": bars[-1][4]} # close do último candle

    async def create_order(self, symbol, side, volume, stop_loss):
        return await asyncio.to_thread(
            self.client.orders.place,
            self.account_id, type="market", symbol=symbol,
            side=side.upper(), volume=volume, stop_loss=stop_loss
        )

# --- Funções de Estado e Lógica ---
def hoje_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")

def salvar_estado(estado: dict) -> None:
    STATE_FILE.write_text(json.dumps(estado, indent=2), encoding="utf-8")

def carregar_estado() -> dict:
    hoje = hoje_utc()
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        padroes_mesclados = {**PADROES_PADRAO, **data.get("padroes", {})}
        if data.get("data") == hoje:
            data["padroes"] = padroes_mesclados
            return data
        # Novo dia
        estado_novo = {"data": hoje, "entradas_hoje": 0, "pausado": data.get("pausado", False), "padroes": padroes_mesclados, "symbol": data.get("symbol", SYMBOL), "timeframe": data.get("timeframe", TIMEFRAME)}
        salvar_estado(estado_novo)
        return estado_novo
    
    estado_novo = {"data": hoje, "entradas_hoje": 0, "pausado": False, "padroes": PADROES_PADRAO.copy(), "symbol": SYMBOL, "timeframe": TIMEFRAME}
    salvar_estado(estado_novo)
    return estado_novo

def calcular_stop_loss(side, preco_entrada, sl_pct):
    if side == "buy": return round(preco_entrada * (1 - sl_pct), 3) # 3 casas para Ouro
    return round(preco_entrada * (1 + sl_pct), 3)

def sinal_estrategia(candles, padroes_ativos):
    if len(candles) < 25: return None, None
    fechados = candles[:-1]
    c3, c2, c1 = fechados[-3], fechados[-2], fechados[-1]
    janela = fechados[-21:-1]
    suporte_recente = min(c[3] for c in janela)
    resistencia_recente = max(c[2] for c in janela)

    def metricas(c):
        _, o, h, l, cl = c
        corpo = abs(cl - o); amp = h - l
        ps = h - max(o, cl); pi = min(o, cl) - l
        return o, h, l, cl, corpo, amp, ps, pi, cl > o, cl < o

    o1, h1, l1, cl1, corpo1, amp1, ps1, pi1, alta1, baixa1 = metricas(c1)
    o2, h2, l2, cl2, corpo2, amp2, _, _, alta2, baixa2 = metricas(c2)
    o3, h3, l3, cl3, corpo3, amp3, _, _, alta3, baixa3 = metricas(c3)
    
    if amp1 == 0 or amp2 == 0 or amp3 == 0: return None, None
    sup = l1 <= suporte_recente * 1.003
    res = h1 >= resistencia_recente * 0.997

    if padroes_ativos.get("martelo") and sup and corpo1 > 0 and pi1 >= 2.0 * corpo1 and ps1 <= 0.35 * corpo1: return "buy", "martelo"
    if padroes_ativos.get("estrela_cadente") and res and corpo1 > 0 and ps1 >= 2.0 * corpo1 and pi1 <= 0.35 * corpo1: return "sell", "estrela_cadente"
    if padroes_ativos.get("tres_soldados") and alta3 and alta2 and alta1 and (corpo3/amp3)>=0.65 and (corpo2/amp2)>=0.65 and (corpo1/amp1)>=0.65 and cl1 > cl2 > cl3 and l3 <= suporte_recente * 1.005: return "buy", "tres_soldados"
    if padroes_ativos.get("tres_corvos") and baixa3 and baixa2 and baixa1 and (corpo3/amp3)>=0.65 and (corpo2/amp2)>=0.65 and (corpo1/amp1)>=0.65 and cl1 < cl2 < cl3 and h3 >= resistencia_recente * 0.995: return "sell", "tres_corvos"
    if padroes_ativos.get("marubozu_alta") and alta1 and (corpo1/amp1) >= 0.85: return "buy", "marubozu_alta"
    if padroes_ativos.get("marubozu_baixa") and baixa1 and (corpo1/amp1) >= 0.85: return "sell", "marubozu_baixa"
    if padroes_ativos.get("engolfo_alta") and sup and baixa2 and alta1 and o1 <= cl2 and cl1 >= o2 and corpo1 > corpo2: return "buy", "engolfo_alta"
    if padroes_ativos.get("engolfo_baixa") and res and alta2 and baixa1 and o1 >= cl2 and cl1 <= o2 and corpo1 > corpo2: return "sell", "engolfo_baixa"
    return None, None

async def executar_entrada(ex_client, app, side, motivo="Sinal automático", symbol=None):
    async with LOCK:
        estado = carregar_estado()
        ativo_alvo = symbol or estado["symbol"]
        if estado["pausado"]: return "Bot pausado."
        if estado["entradas_hoje"] >= MAX_DAILY_TRADES: return "Limite diário atingido."

        try:
            ticker = await ex_client.get_ticker(ativo_alvo)
            preco_atual = float(ticker["last"])
            sl_price = calcular_stop_loss(side, preco_atual, STOP_LOSS_PCT)
            
            ordem = await ex_client.create_order(ativo_alvo, side, LOT_SIZE, sl_price)
            estado["entradas_hoje"] += 1
            salvar_estado(estado)

            msg = (f"<b>Entrada Executada ({motivo})</b>\nPar: <code>{ativo_alvo}</code> | Lado: <b>{side.upper()}</b>\n"
                   f"Lote: <code>{LOT_SIZE}</code> | Preço: <code>{preco_atual}</code>\n"
                   f"Stop Loss: <code>{sl_price}</code>\nEntradas hoje: <b>{estado['entradas_hoje']}/{MAX_DAILY_TRADES}</b>")
            await app.bot.send_message(chat_id=ALLOWED_CHAT_ID, text=msg, parse_mode="HTML")
            return f"Ordem enviada: {side.upper()} em {ativo_alvo}."
        except Exception as e:
            logger.error(f"Erro na ordem: {e}")
            return f"Erro ao enviar ordem: {e}"

async def loop_mercado(app):
    ex_client = ExnessTickerClient()
    app.bot_data["ex_client"] = ex_client
    logger.info("Conectado ao TickerAll.")

    while True:
        try:
            estado = carregar_estado()
            if not estado["pausado"] and estado["entradas_hoje"] < MAX_DAILY_TRADES:
                candles = await ex_client.get_candles(estado["symbol"], estado["timeframe"])
                lado, padrao = sinal_estrategia(candles, estado["padroes"])
                if lado and padrao:
                    await executar_entrada(ex_client, app, lado, motivo=padrao, symbol=estado["symbol"])
        except Exception as e:
            logger.error(f"Erro no loop: {e}")
        await asyncio.sleep(60) # Checa a cada 60 segundos

# --- Comandos do Telegram ---
def autorizado(update: Update) -> bool:
    return update.effective_chat.id == ALLOWED_CHAT_ID

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not autorizado(update): return
    estado = carregar_estado()
    await update.message.reply_text(f"Status: {'PAUSADO' if estado['pausado'] else 'ATIVO'}\nAtivo: {estado['symbol']} | TF: {estado['timeframe']}\nEntradas: {estado['entradas_hoje']}/{MAX_DAILY_TRADES}\nLote: {LOT_SIZE}")

async def cmd_pausar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not autorizado(update): return
    async with LOCK:
        estado = carregar_estado(); estado["pausado"] = True; salvar_estado(estado)
    await update.message.reply_text("Bot pausado.")

async def cmd_retomar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not autorizado(update): return
    async with LOCK:
        estado = carregar_estado(); estado["pausado"] = False; salvar_estado(estado)
    await update.message.reply_text("Bot retomado.")

async def cmd_ativo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not autorizado(update): return
    args = context.args
    if len(args) != 1: return await update.message.reply_text("Use: /ativo XAUUSDm")
    async with LOCK:
        estado = carregar_estado(); estado["symbol"] = args[0].upper(); salvar_estado(estado)
    await update.message.reply_text(f"Ativo alterado para {args[0].upper()}")

async def cmd_entrada(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not autorizado(update): return
    args = context.args
    if len(args) != 1 or args[0].lower() not in ("buy", "sell"): return await update.message.reply_text("Use: /entrada buy")
    ex = context.application.bot_data.get("ex_client")
    res = await executar_entrada(ex, context.application, args[0].lower(), motivo="Manual")
    await update.message.reply_text(res)

async def post_init(app: Application):
    app.create_task(loop_mercado(app))

def main():
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("pausar", cmd_pausar))
    app.add_handler(CommandHandler("retomar", cmd_retomar))
    app.add_handler(CommandHandler("ativo", cmd_ativo))
    app.add_handler(CommandHandler("entrada", cmd_entrada))
    logger.info("Bot iniciado...")
    app.run_polling(drop_pending_updates=True)

if _name_ == "_main_":
    main(
