"""
antigravity/multi_asset/adapters/mt5_adapter.py
================================================================================
MetaTrader 5 VenueAdapter（Agy Multi-Asset OS 契約準拠）

- VenueAdapter を実装し、FX / CFD / Futures（MT5銘柄）を Pod から隔離
- MetaTrader5 Python package が無い / 端末未接続時は paper モードで安全に動作
- 実発注は ENABLE_MT5_REAL=true かつ initialize 成功時のみ

環境変数:
  MT5_TERMINAL_PATH   MT5 terminal64.exe パス（Windows 実機）
  MT5_LOGIN           口座番号
  MT5_PASSWORD        パスワード
  MT5_SERVER          サーバ名
  MT5_SYMBOL_SUFFIX   ブローカー接尾辞（例: .a / m）空可
  ENABLE_MT5_REAL     true で実発注（既定 false）

注意:
  MetaTrader5 公式パッケージは Windows 向け。Linux では paper / リモート端末前提。
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from antigravity.multi_asset.contracts.margin import MarginSnapshot
from antigravity.multi_asset.contracts.pod_io import ExecutionReport, OrderIntent
from antigravity.multi_asset.contracts.venue_adapter import VenueAdapter

logger = logging.getLogger("antigravity.multi_asset.adapters.mt5")
JST = timezone(timedelta(hours=9))

try:
    import MetaTrader5 as mt5  # type: ignore

    _MT5_IMPORT_OK = True
except Exception:  # pragma: no cover - optional dependency
    mt5 = None  # type: ignore
    _MT5_IMPORT_OK = False


@dataclass
class MT5Tick:
    """正規化 tick（BTC / OANDA ラインと同型のフィールド）"""

    timestamp: float
    instrument: str
    bid: float
    ask: float
    mid: float
    spread: float
    spread_pips: float
    volume: float = 0.0
    session: str = ""


class MT5Risk:
    """MT5 向け発注前ガード（Pod 戦略とは独立）"""

    def __init__(
        self,
        max_spread_pips: float = 3.0,
        max_lot_map: Optional[Dict[str, float]] = None,
        daily_cb_limit: float = -15000.0,
    ):
        self.max_spread_pips = float(os.getenv("MT5_MAX_SPREAD_PIPS", str(max_spread_pips)))
        self.max_lot_map = max_lot_map or {
            "USDJPY": 3.0,
            "EURJPY": 2.0,
            "GBPJPY": 2.0,
            "EURUSD": 3.0,
        }
        self.daily_cb_limit = daily_cb_limit
        self.daily_pnl: float = 0.0
        self.is_halted: bool = False

    def pre_order_check(self, symbol: str, lots: float, spread_pips: float) -> Tuple[bool, str]:
        if self.is_halted:
            return False, "MT5Risk halted"
        if self.daily_pnl <= self.daily_cb_limit:
            return False, f"daily CB ({self.daily_pnl:.0f} <= {self.daily_cb_limit:.0f})"
        if spread_pips > self.max_spread_pips:
            return False, f"spread shock {spread_pips:.2f}p > {self.max_spread_pips:.2f}p"
        base = symbol.upper().replace("_", "").replace(".", "")
        # strip common suffixes length 1-2 letters at end after 6-char pair
        key = base[:6] if len(base) >= 6 else base
        max_lot = self.max_lot_map.get(key, self.max_lot_map.get(symbol, 2.0))
        if lots > max_lot:
            return False, f"lot cap {lots} > {max_lot}"
        return True, "ok"


class MT5Adapter(VenueAdapter):
    """
    MetaTrader 5 VenueAdapter。

    paper_mode=True（既定）では端末に触れず擬似残高・擬似約定を返す。
    """

    venue = "mt5"

    def __init__(
        self,
        *,
        login: Optional[int] = None,
        password: Optional[str] = None,
        server: Optional[str] = None,
        terminal_path: Optional[str] = None,
        symbol_suffix: Optional[str] = None,
        enable_real: Optional[bool] = None,
        paper_balance: float = 1_000_000.0,
        risk: Optional[MT5Risk] = None,
    ):
        self.login = int(login or os.getenv("MT5_LOGIN", "0") or 0)
        self.password = password if password is not None else os.getenv("MT5_PASSWORD", "")
        self.server = server if server is not None else os.getenv("MT5_SERVER", "")
        self.terminal_path = terminal_path if terminal_path is not None else os.getenv("MT5_TERMINAL_PATH", "")
        self.symbol_suffix = (
            symbol_suffix if symbol_suffix is not None else os.getenv("MT5_SYMBOL_SUFFIX", "")
        )
        env_real = os.getenv("ENABLE_MT5_REAL", "false").lower() in ("1", "true", "yes")
        self.enable_real = env_real if enable_real is None else bool(enable_real)
        self.risk = risk or MT5Risk()

        self._connected = False
        self._paper = True
        self._paper_balance = float(paper_balance)
        self._paper_equity = float(paper_balance)
        self._paper_positions: Dict[str, Dict[str, Any]] = {}
        self._paper_orders: Dict[str, Dict[str, Any]] = {}
        self._order_seq = 0
        self._stream_stop = threading.Event()
        self._stream_thread: Optional[threading.Thread] = None
        self._last_ticks: Dict[str, MT5Tick] = {}

        if self.enable_real:
            ok, reason = self.connect()
            if not ok:
                logger.warning(f"[MT5] real connect failed → paper fallback: {reason}")
                self._paper = True
                self.enable_real = False
            else:
                self._paper = False
        else:
            self._paper = True
            logger.info("[MT5] paper mode (ENABLE_MT5_REAL=false or unset)")

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def connect(self) -> Tuple[bool, str]:
        if not _MT5_IMPORT_OK or mt5 is None:
            return False, "MetaTrader5 package not installed (Windows + pip install MetaTrader5)"
        kwargs: Dict[str, Any] = {}
        if self.terminal_path:
            kwargs["path"] = self.terminal_path
        if self.login:
            kwargs["login"] = self.login
        if self.password:
            kwargs["password"] = self.password
        if self.server:
            kwargs["server"] = self.server
        try:
            if not mt5.initialize(**kwargs):
                err = mt5.last_error()
                return False, f"initialize failed: {err}"
            info = mt5.account_info()
            if info is None:
                mt5.shutdown()
                return False, f"account_info None: {mt5.last_error()}"
            self._connected = True
            self._paper = False
            logger.info(
                f"[MT5] connected login={info.login} server={info.server} "
                f"balance={info.balance} currency={info.currency}"
            )
            return True, "ok"
        except Exception as e:
            return False, str(e)

    def disconnect(self) -> None:
        self.stop_market()
        if self._connected and mt5 is not None:
            try:
                mt5.shutdown()
            except Exception:
                pass
        self._connected = False

    def is_paper(self) -> bool:
        return self._paper

    def resolve_symbol(self, symbol: str) -> str:
        s = symbol.replace("_", "").replace("/", "")
        if self.symbol_suffix and not s.endswith(self.symbol_suffix):
            return f"{s}{self.symbol_suffix}"
        return s

    # ------------------------------------------------------------------
    # VenueAdapter
    # ------------------------------------------------------------------
    def subscribe_market(
        self,
        symbols: List[str],
        on_tick: Callable[[Dict[str, Any]], None],
    ) -> None:
        """Tick 購読（ポーリング）。既存スレッドがあれば停止して再開。"""
        self.stop_market()
        self._stream_stop.clear()
        resolved = [self.resolve_symbol(s) for s in symbols]

        def _loop() -> None:
            interval = float(os.getenv("MT5_TICK_POLL_SEC", "0.5"))
            while not self._stream_stop.is_set():
                for sym in resolved:
                    tick = self.get_tick(sym)
                    if tick is None:
                        continue
                    payload = {
                        "venue": self.venue,
                        "symbol": sym,
                        "timestamp": tick.timestamp,
                        "bid": tick.bid,
                        "ask": tick.ask,
                        "mid": tick.mid,
                        "spread": tick.spread,
                        "spread_pips": tick.spread_pips,
                        "volume": tick.volume,
                        "paper": self._paper,
                    }
                    try:
                        on_tick(payload)
                    except Exception as e:
                        logger.warning(f"[MT5] on_tick error: {e}")
                time.sleep(max(0.05, interval))

        self._stream_thread = threading.Thread(target=_loop, name="mt5-tick-poll", daemon=True)
        self._stream_thread.start()
        logger.info(f"[MT5] subscribe_market started symbols={resolved} paper={self._paper}")

    def stop_market(self) -> None:
        self._stream_stop.set()
        if self._stream_thread and self._stream_thread.is_alive():
            self._stream_thread.join(timeout=2.0)
        self._stream_thread = None

    def get_tick(self, symbol: str) -> Optional[MT5Tick]:
        sym = self.resolve_symbol(symbol)
        if self._paper or not self._connected or mt5 is None:
            # paper: random-walk mid each poll（タイムスタンプは必ず更新）
            defaults = {
                "USDJPY": 150.00,
                "EURJPY": 160.00,
                "GBPJPY": 190.00,
                "EURUSD": 1.0800,
            }
            base = sym[:6] if len(sym) >= 6 else sym
            pip = 0.01 if "JPY" in base else 0.0001
            last = self._last_ticks.get(sym)
            mid = float(last.mid) if last else float(defaults.get(base, 100.0))
            mid = mid + random.gauss(0.0, pip * 0.35)
            spread = pip * (1.0 + abs(random.gauss(0.2, 0.15)))
            tick = MT5Tick(
                timestamp=time.time(),
                instrument=sym,
                bid=mid - spread / 2,
                ask=mid + spread / 2,
                mid=mid,
                spread=spread,
                spread_pips=spread / pip if pip > 0 else 0.0,
            )
            self._last_ticks[sym] = tick
            return tick

        try:
            if not mt5.symbol_select(sym, True):
                logger.warning(f"[MT5] symbol_select failed: {sym} {mt5.last_error()}")
                return None
            t = mt5.symbol_info_tick(sym)
            if t is None:
                return None
            bid, ask = float(t.bid), float(t.ask)
            mid = (bid + ask) / 2.0
            spread = max(0.0, ask - bid)
            info = mt5.symbol_info(sym)
            point = float(info.point) if info else (0.01 if "JPY" in sym else 0.0001)
            pip = point * 10 if point < 0.001 or (info and info.digits in (3, 5)) else point
            # JPY pairs: 1 pip = 0.01; 5-digit → point=0.001 → pip=0.01
            if "JPY" in sym:
                pip = 0.01
            elif info and getattr(info, "digits", 0) in (3, 5):
                pip = point * 10
            else:
                pip = 0.0001
            tick = MT5Tick(
                timestamp=float(t.time) if t.time else time.time(),
                instrument=sym,
                bid=bid,
                ask=ask,
                mid=mid,
                spread=spread,
                spread_pips=spread / pip if pip > 0 else 0.0,
                volume=float(getattr(t, "volume", 0) or 0),
            )
            self._last_ticks[sym] = tick
            return tick
        except Exception as e:
            logger.warning(f"[MT5] get_tick error {sym}: {e}")
            return None

    def submit_order(self, intent: OrderIntent) -> ExecutionReport:
        now = time.time()
        sym = self.resolve_symbol(intent.symbol)
        side = intent.side.upper()
        lots = float(intent.qty)
        tick = self.get_tick(sym)
        spread_pips = tick.spread_pips if tick else 99.0
        ok, reason = self.risk.pre_order_check(sym, lots, spread_pips)
        if not ok:
            return ExecutionReport(
                asset_class=intent.asset_class or "FX",
                symbol=sym,
                venue=self.venue,
                order_id="",
                status="REJECTED",
                side=side,
                target_qty=lots,
                signal_id=intent.signal_id,
                strategy_id=intent.strategy_id,
                timestamp=now,
                raw={"reason": reason, "paper": self._paper},
            )

        if self._paper or not self.enable_real or not self._connected:
            return self._paper_fill(intent, sym, tick)

        assert mt5 is not None
        order_type_map = {
            ("BUY", "MARKET"): mt5.ORDER_TYPE_BUY,
            ("SELL", "MARKET"): mt5.ORDER_TYPE_SELL,
            ("BUY", "LIMIT"): mt5.ORDER_TYPE_BUY_LIMIT,
            ("SELL", "LIMIT"): mt5.ORDER_TYPE_SELL_LIMIT,
        }
        otype_key = (side, intent.order_type.upper() if intent.order_type else "MARKET")
        if otype_key not in order_type_map and intent.order_type.upper() == "PEG":
            otype_key = (side, "LIMIT")
        if otype_key not in order_type_map:
            otype_key = (side, "MARKET")

        price = intent.limit_price
        if price is None and tick:
            price = tick.ask if side == "BUY" else tick.bid
        if price is None:
            return ExecutionReport(
                asset_class=intent.asset_class or "FX",
                symbol=sym,
                venue=self.venue,
                order_id="",
                status="REJECTED",
                side=side,
                target_qty=lots,
                timestamp=now,
                raw={"reason": "no price"},
            )

        filling = mt5.ORDER_FILLING_IOC
        info = mt5.symbol_info(sym)
        if info is not None:
            filling_modes = getattr(info, "filling_mode", 0)
            # prefer IOC then FOK then RETURN
            if filling_modes & 1:
                filling = mt5.ORDER_FILLING_FOK
            elif filling_modes & 2:
                filling = mt5.ORDER_FILLING_IOC
            else:
                filling = mt5.ORDER_FILLING_RETURN

        request = {
            "action": mt5.TRADE_ACTION_DEAL if otype_key[1] == "MARKET" else mt5.TRADE_ACTION_PENDING,
            "symbol": sym,
            "volume": lots,
            "type": order_type_map[otype_key],
            "price": float(price),
            "deviation": int(intent.extra.get("deviation", 20)),
            "magic": int(intent.extra.get("magic", 521001)),
            "comment": (intent.client_order_id or intent.strategy_id or "agy")[:31],
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": filling,
        }
        if intent.reduce_only:
            request["position"] = intent.extra.get("position_ticket")

        result = mt5.order_send(request)
        if result is None:
            return ExecutionReport(
                asset_class=intent.asset_class or "FX",
                symbol=sym,
                venue=self.venue,
                order_id="",
                status="REJECTED",
                side=side,
                target_qty=lots,
                timestamp=now,
                raw={"reason": str(mt5.last_error()), "request": request},
            )

        status = "FILLED" if result.retcode == mt5.TRADE_RETCODE_DONE else "REJECTED"
        if result.retcode == mt5.TRADE_RETCODE_DONE and otype_key[1] != "MARKET":
            status = "NEW"
        return ExecutionReport(
            asset_class=intent.asset_class or "FX",
            symbol=sym,
            venue=self.venue,
            order_id=str(result.order or result.deal or ""),
            fill_id=str(result.deal or ""),
            status=status,
            side=side,
            target_qty=lots,
            actual_qty=float(result.volume) if status == "FILLED" else 0.0,
            price=float(result.price) if result.price else float(price),
            signal_id=intent.signal_id,
            strategy_id=intent.strategy_id,
            timestamp=now,
            raw={
                "retcode": result.retcode,
                "comment": result.comment,
                "request_id": result.request_id,
                "paper": False,
            },
        )

    def _paper_fill(self, intent: OrderIntent, sym: str, tick: Optional[MT5Tick]) -> ExecutionReport:
        now = time.time()
        self._order_seq += 1
        oid = f"PAPER-{self._order_seq}"
        side = intent.side.upper()
        lots = float(intent.qty)
        if tick is None:
            px = float(intent.limit_price or 0.0)
        else:
            px = tick.ask if side == "BUY" else tick.bid
            if intent.order_type.upper() == "LIMIT" and intent.limit_price is not None:
                # simple immediate fill if marketable
                if side == "BUY" and intent.limit_price < tick.ask:
                    return ExecutionReport(
                        asset_class=intent.asset_class or "FX",
                        symbol=sym,
                        venue=self.venue,
                        order_id=oid,
                        status="NEW",
                        side=side,
                        target_qty=lots,
                        signal_id=intent.signal_id,
                        strategy_id=intent.strategy_id,
                        timestamp=now,
                        raw={"paper": True, "resting": True},
                    )
                if side == "SELL" and intent.limit_price > tick.bid:
                    return ExecutionReport(
                        asset_class=intent.asset_class or "FX",
                        symbol=sym,
                        venue=self.venue,
                        order_id=oid,
                        status="NEW",
                        side=side,
                        target_qty=lots,
                        signal_id=intent.signal_id,
                        strategy_id=intent.strategy_id,
                        timestamp=now,
                        raw={"paper": True, "resting": True},
                    )
                px = float(intent.limit_price)

        signed = lots if side == "BUY" else -lots
        pos = self._paper_positions.get(sym, {"qty": 0.0, "avg_price": 0.0})
        new_qty = float(pos["qty"]) + signed
        if abs(new_qty) < 1e-12:
            self._paper_positions.pop(sym, None)
        else:
            self._paper_positions[sym] = {"qty": new_qty, "avg_price": px, "side": "BUY" if new_qty > 0 else "SELL"}

        return ExecutionReport(
            asset_class=intent.asset_class or "FX",
            symbol=sym,
            venue=self.venue,
            order_id=oid,
            fill_id=oid,
            status="FILLED",
            side=side,
            target_qty=lots,
            actual_qty=lots,
            price=float(px),
            signal_id=intent.signal_id,
            strategy_id=intent.strategy_id,
            timestamp=now,
            raw={"paper": True},
        )

    def cancel_order(self, order_id: str, *, symbol: Optional[str] = None) -> ExecutionReport:
        now = time.time()
        if self._paper or not self._connected or mt5 is None:
            self._paper_orders.pop(str(order_id), None)
            return ExecutionReport(
                asset_class="FX",
                symbol=symbol or "",
                venue=self.venue,
                order_id=str(order_id),
                status="CANCELED",
                timestamp=now,
                raw={"paper": True},
            )
        try:
            ticket = int(order_id)
        except ValueError:
            return ExecutionReport(
                asset_class="FX",
                symbol=symbol or "",
                venue=self.venue,
                order_id=str(order_id),
                status="REJECTED",
                timestamp=now,
                raw={"reason": "order_id must be int ticket"},
            )
        request = {
            "action": mt5.TRADE_ACTION_REMOVE,
            "order": ticket,
        }
        result = mt5.order_send(request)
        ok = result is not None and result.retcode == mt5.TRADE_RETCODE_DONE
        return ExecutionReport(
            asset_class="FX",
            symbol=symbol or "",
            venue=self.venue,
            order_id=str(order_id),
            status="CANCELED" if ok else "REJECTED",
            timestamp=now,
            raw={"retcode": getattr(result, "retcode", None), "error": None if ok else mt5.last_error()},
        )

    def get_orders(self, *, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        if self._paper or not self._connected or mt5 is None:
            rows = list(self._paper_orders.values())
            if symbol:
                sym = self.resolve_symbol(symbol)
                rows = [r for r in rows if r.get("symbol") == sym]
            return rows
        orders = mt5.orders_get(symbol=self.resolve_symbol(symbol)) if symbol else mt5.orders_get()
        if not orders:
            return []
        out = []
        for o in orders:
            out.append(
                {
                    "ticket": o.ticket,
                    "symbol": o.symbol,
                    "type": o.type,
                    "volume": o.volume_current,
                    "price_open": o.price_open,
                    "sl": o.sl,
                    "tp": o.tp,
                    "magic": o.magic,
                    "comment": o.comment,
                }
            )
        return out

    def get_positions(self, *, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        if self._paper or not self._connected or mt5 is None:
            rows = []
            for sym, p in self._paper_positions.items():
                if symbol and self.resolve_symbol(symbol) != sym:
                    continue
                rows.append(
                    {
                        "symbol": sym,
                        "qty": p["qty"],
                        "avg_price": p["avg_price"],
                        "side": p.get("side"),
                        "paper": True,
                    }
                )
            return rows
        positions = (
            mt5.positions_get(symbol=self.resolve_symbol(symbol)) if symbol else mt5.positions_get()
        )
        if not positions:
            return []
        out = []
        for p in positions:
            out.append(
                {
                    "ticket": p.ticket,
                    "symbol": p.symbol,
                    "qty": float(p.volume) * (1 if p.type == mt5.POSITION_TYPE_BUY else -1),
                    "avg_price": float(p.price_open),
                    "profit": float(p.profit),
                    "swap": float(p.swap),
                    "magic": p.magic,
                    "comment": p.comment,
                }
            )
        return out

    def get_balance(self) -> Dict[str, Any]:
        if self._paper or not self._connected or mt5 is None:
            return {
                "venue": self.venue,
                "paper": True,
                "balance": self._paper_balance,
                "equity": self._paper_equity,
                "currency": "JPY",
                "timestamp": time.time(),
            }
        info = mt5.account_info()
        if info is None:
            return {"venue": self.venue, "error": str(mt5.last_error())}
        return {
            "venue": self.venue,
            "paper": False,
            "login": info.login,
            "server": info.server,
            "balance": float(info.balance),
            "equity": float(info.equity),
            "margin": float(info.margin),
            "margin_free": float(info.margin_free),
            "margin_level": float(info.margin_level) if info.margin_level else None,
            "currency": info.currency,
            "leverage": int(info.leverage),
            "timestamp": time.time(),
        }

    def get_margin(self, *, symbol: Optional[str] = None) -> MarginSnapshot:
        bal = self.get_balance()
        if bal.get("paper"):
            used = 0.0
            for p in self.get_positions(symbol=symbol):
                used += abs(float(p.get("qty", 0))) * float(p.get("avg_price", 0)) * 0.01  # ~100x lev approx
            free = float(bal.get("balance", 0)) - used
            return MarginSnapshot(
                initial_margin=used,
                maintenance_margin=used * 0.5,
                leverage=100.0,
                available_margin=max(0.0, free),
                used_margin=used,
                currency=str(bal.get("currency", "JPY")),
                extra={"paper": True, "symbol": symbol},
            )
        used = float(bal.get("margin") or 0.0)
        free = float(bal.get("margin_free") or 0.0)
        lev = float(bal.get("leverage") or 1.0)
        return MarginSnapshot(
            initial_margin=used,
            maintenance_margin=used * 0.5,
            leverage=lev,
            available_margin=free,
            used_margin=used,
            currency=str(bal.get("currency", "JPY")),
            extra={"symbol": symbol, "margin_level": bal.get("margin_level")},
        )

    def fetch_instrument_spec(self, symbol: str):
        """MT5 symbol_info → InstrumentSpec（端末接続時）。paper では推定値。"""
        from antigravity.multi_asset.contracts.instrument import InstrumentSpec

        sym = self.resolve_symbol(symbol)
        if self._paper or not self._connected or mt5 is None:
            jpy = "JPY" in sym
            return InstrumentSpec(
                asset_class="FX",
                symbol=sym,
                venue=self.venue,
                tick_size=0.001 if jpy else 0.00001,
                lot_size=0.01,
                contract_multiplier=100_000.0,
                currency="JPY" if jpy else "USD",
                session="FX_24x5",
                expiry=None,
                quote_currency="JPY" if jpy else "USD",
                extra={"paper": True},
            )
        info = mt5.symbol_info(sym)
        if info is None:
            raise RuntimeError(f"symbol_info failed: {sym} {mt5.last_error()}")
        return InstrumentSpec(
            asset_class="FX",
            symbol=sym,
            venue=self.venue,
            tick_size=float(info.point),
            lot_size=float(info.volume_min),
            contract_multiplier=float(info.trade_contract_size),
            currency=info.currency_profit,
            session="FX_24x5",
            expiry=None,
            quote_currency=info.currency_profit,
            extra={
                "digits": info.digits,
                "volume_step": info.volume_step,
                "volume_max": info.volume_max,
                "trade_mode": info.trade_mode,
            },
        )


def smoke_paper() -> Dict[str, Any]:
    """依存なしの paper スモーク。"""
    ad = MT5Adapter(enable_real=False)
    ticks: List[Dict[str, Any]] = []

    def on_tick(t: Dict[str, Any]) -> None:
        ticks.append(t)

    ad.subscribe_market(["USDJPY"], on_tick)
    time.sleep(0.6)
    ad.stop_market()
    rep = ad.submit_order(
        OrderIntent(
            asset_class="FX",
            symbol="USDJPY",
            venue="mt5",
            side="BUY",
            qty=0.1,
            order_type="MARKET",
            strategy_id="smoke",
        )
    )
    return {
        "paper": ad.is_paper(),
        "ticks": len(ticks),
        "order_status": rep.status,
        "balance": ad.get_balance(),
        "positions": ad.get_positions(),
        "margin": ad.get_margin().to_dict(),
        "spec": ad.fetch_instrument_spec("USDJPY").to_dict(),
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(smoke_paper())
