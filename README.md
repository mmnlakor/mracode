# APEX ASSIS MT5 Bot

Python port of the TradingView indicator APEX ASSIS v1.2. Runs MetaTrader 5 under Wine on Railway.

## How it trades
- A Bollinger/Keltner squeeze builds a box. A candle closing outside it triggers a market order.
- Filters: EMA20/50, RSI, box size, cooldown, and the WAT session windows with their BUY/SELL bias.
- SL = other side of the box plus an ATR buffer (gold 1.2, SEK/NOK/MXN/ZAR 0.8, others 0.5).
- TP = RISK_REWARD x the real risk from your fill price. No break-even or trailing (the indicator has none).
- Nothing is traded from history at start-up.

## Deploy
1. Create a new GitHub repo and upload the contents of the zip (keep the `bot` and `tests` folders).
2. Railway: New Project, Deploy from GitHub repo. It builds the `Dockerfile`.
3. Add the variables from `.env.example`. Give the service about 1.5 GB of memory or more.
4. Wait for "APEX ASSIS bot started" in Telegram.

## Another broker
Change `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER` and `MT5_SERVER_ADDRESS` (host name from your broker, or
delete it to use only the server name). If the server is still not found, set `MT5_SETUP_URL` to the broker's
own installer and redeploy. Check symbol names: many brokers add suffixes (e.g. `EURUSDm`).
Each service runs one account; for a second account, create a second service.

## Pairs
`PAIRS=EURUSD,XAUUSD::0.02,GBPAUD:M15:0.05`
The strategy has session windows for: USDSEK, USDNOK, AUDNZD, AUDCAD, NZDCAD, EURGBP, GBPAUD, EURAUD,
USDMXN, USDZAR, EURUSD, XAUUSD. Other symbols do not trade unless `TRADE_UNLISTED_PAIRS=true`
(then: both directions, any hour). More pairs need more memory.

## Telegram commands (your private chat only)
/status, /positions, /pause, /resume, /close SYMBOL, /close all, /help

## Notes
- Chat IDs: send /start to your bot, then run `python get_chat_id.py <TOKEN>`.
- Signals can differ from TradingView because broker candles differ.
- Test on a demo account first. Tests: `python tests/test_bot.py`
