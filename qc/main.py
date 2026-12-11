# region imports
from AlgorithmImports import *
# endregion
# QQQ LEAPS Call "Infinite Roll" -- QuantConnect LEAN port on real QQQ option data.
# Rules (from the original engine):
#   Entry   : today's open <= prev close * (1 + gap)  -> buy the latest quarterly LEAPS call with
#             DTE in [dte_min, dte_max] nearest to entry_delta; budget = 10% of cash if cash > 40% NAV,
#             5% if 10% < cash <= 40%, skip otherwise.
#   Harvest : held delta >= harvest_delta -> sell, re-open the same number of contracts at entry_delta
#   Forced  : DTE <= forced_dte -> same roll; skipped (position kept) if not even 1 contract is affordable
#   Snipe   : any held delta < snipe_delta, cash > 10% NAV, 30-day cooldown -> entry rule without a gap
# QC specifics: deltas come from QC's daily option-universe greeks (prior close); contracts are
# subscribed at hourly resolution so the book is marked on live quotes and orders fill at bid/ask;
# decisions run once a day at 10:01 ET (after the first hourly bar, whose open is the day's open).

PARAMS = {"entry_delta": 0.70, "harvest_delta": 0.90, "gap": -0.01,
          "cash_hi": 0.40, "cash_lo": 0.10, "size_hi": 0.10, "size_mid": 0.05,
          "dte_min": 650, "dte_max": 800, "forced_dte": 300,
          "snipe_delta": 0.50, "snipe_cash": 0.10, "snipe_cd": 30,
          "start": "2012-01-01", "end": "2026-12-09", "cash": 100000}


class LeapsInfiniteRoll(QCAlgorithm):
    def initialize(self):
        g = lambda k: self.get_parameter(k, str(PARAMS[k]))
        self.p = {k: (float(g(k)) if k not in ("start", "end") else g(k)) for k in PARAMS}
        s = datetime.strptime(self.p["start"], "%Y-%m-%d")
        e = datetime.strptime(self.p["end"], "%Y-%m-%d")
        self.set_start_date(s.year, s.month, s.day)
        self.set_end_date(e.year, e.month, e.day)
        self.set_cash(self.p["cash"])
        self.set_brokerage_model(BrokerageName.INTERACTIVE_BROKERS_BROKERAGE, AccountType.MARGIN)
        self.set_security_initializer(BrokerageModelSecurityInitializer(
            self.brokerage_model, FuncSecuritySeeder(self.get_last_known_prices)))
        eq = self.add_equity("QQQ", Resolution.HOUR, data_normalization_mode=DataNormalizationMode.RAW)
        self.qqq = eq.symbol
        self.set_benchmark(self.qqq)
        self.prev_close = None
        self.today_open = None
        self.delta = {}            # option symbol -> last known delta
        self.chain_px = {}         # option symbol -> price from QC's daily option chain (fallback quote)
        self.last_snipe = None
        self.n = {"entry": 0, "snipe": 0, "harvest": 0, "forced": 0, "roll_skip": 0, "no_contract": 0,
                  "no_quote": 0, "hard_exit": 0, "exercised": 0, "stale_skip": 0}
        self.schedule.on(self.date_rules.every_day(self.qqq),
                         self.time_rules.after_market_open(self.qqq, 31), self.daily)

    # ---------- data ----------
    def on_data(self, data):
        bar = data.bars.get(self.qqq)
        if bar is None:
            return
        if bar.end_time.hour == 10 and bar.end_time.minute == 0:
            self.today_open = bar.open
        if bar.end_time.hour == 16:
            self.prev_close = bar.close

    def holdings(self):
        return [h for h in self.portfolio.values()
                if h.invested and h.symbol.security_type == SecurityType.OPTION]

    def cash_frac(self):
        tpv = self.portfolio.total_portfolio_value
        return self.portfolio.cash / tpv if tpv > 0 else 1.0

    @staticmethod
    def std_monthly(d):
        # 3rd Friday (Thursday before a holiday); before 2015 OCC dated monthlies on the Saturday after
        return (15 <= d.day <= 21 and d.weekday() in (3, 4)) or (16 <= d.day <= 22 and d.weekday() == 5)

    def load_chain(self):
        calls = []
        for c in self.option_chain(self.qqq):
            if c.right != OptionRight.CALL:
                continue
            try:
                d = float(c.greeks.delta)
            except Exception:
                continue
            if d <= 0 or d >= 1:
                continue
            self.delta[c.symbol] = d
            px = 0.0
            for attr in ("ask_price", "last_price", "close"):
                try:
                    v = float(getattr(c, attr))
                except Exception:
                    v = 0.0
                if v > 0:
                    px = v
                    break
            self.chain_px[c.symbol] = px
            calls.append((c.symbol, c.expiry, c.strike, d))
        return calls

    def pick(self, calls):
        today = self.time.date()
        cands = [x for x in calls if self.std_monthly(x[1].date())]
        win = [x for x in cands if self.p["dte_min"] <= (x[1].date() - today).days <= self.p["dte_max"]]
        quarterly = [x for x in win if x[1].month in (3, 6, 9, 12)]
        pool = quarterly or win
        if not pool:  # fallback: nearest standard expiry beyond dte_min
            later = [x for x in cands if (x[1].date() - today).days >= self.p["dte_min"]]
            if not later:
                return None
            exp = min(x[1] for x in later)
            pool = [x for x in later if x[1] == exp]
        exp = max(x[1] for x in pool)
        at = [x for x in pool if x[1] == exp]
        return min(at, key=lambda x: abs(x[3] - self.p["entry_delta"]))[0]

    def ask_of(self, sym):
        # live quote if the contract already has one; otherwise QC's daily chain price
        sec = self.securities[sym]
        px = sec.ask_price if sec.ask_price > 0 else sec.price
        if px <= 0:
            px = self.chain_px.get(sym, 0.0)
        return px

    def tradable(self, sym):
        # QC's option data has gaps for some contracts; an order on a contract without a recent
        # quote would sit unfilled for months, so such contracts are left alone.
        if self.transactions.get_open_orders(sym):
            return False
        last = self.securities[sym].get_last_data()
        return last is not None and (self.time - last.end_time).days <= 5

    def bid_of(self, sym):
        sec = self.securities[sym]
        px = sec.bid_price if sec.bid_price > 0 else sec.price
        if px <= 0:
            px = self.chain_px.get(sym, 0.0) * 0.95
        return px

    def buy(self, sym, qty, tag):
        if qty <= 0:
            return False
        t = self.market_order(sym, int(qty), tag=tag)
        return t.status != OrderStatus.INVALID

    # ---------- rules ----------
    def entry(self, calls, tag):
        cf = self.cash_frac()
        if cf > self.p["cash_hi"]:
            budget = self.portfolio.cash * self.p["size_hi"]
        elif cf > self.p["cash_lo"]:
            budget = self.portfolio.cash * self.p["size_mid"]
        else:
            return False
        sym = self.pick(calls)
        if sym is None:
            self.n["no_contract"] += 1
            return False
        self.add_option_contract(sym, Resolution.HOUR)
        if not self.tradable(sym):
            self.n["no_quote"] += 1
            return False
        ask = self.ask_of(sym)
        if ask <= 0:
            return False
        qty = int(budget // (ask * 100 + 1.0))
        if qty < 1:
            return False
        ok = self.buy(sym, qty, tag)
        if ok:
            self.n[tag] += 1
        return ok

    def roll(self, h, calls, tag):
        new = self.pick(calls)
        if new is None or new == h.symbol:
            return
        if not self.tradable(h.symbol):
            self.n["stale_skip"] += 1
            return
        self.add_option_contract(new, Resolution.HOUR)
        ask = self.ask_of(new)
        bid = self.bid_of(h.symbol)
        n_old = int(h.quantity)
        if ask <= 0 or not self.tradable(new):
            self.n["no_quote"] += 1
            return
        avail = self.portfolio.cash + bid * 100 * n_old * 0.99
        if avail < ask * 100 + 1.0:
            self.n["roll_skip"] += 1
            return
        t = self.market_order(h.symbol, -n_old, tag=tag + "_close")
        # if the sale has not filled yet (no quote this bar) it stays working and fills on the next
        # bar; size the new leg on the expected proceeds. Contracts are never unsubscribed by hand
        # (that cancels working orders); LEAN delists them at expiry.
        budget = self.portfolio.cash if t.status == OrderStatus.FILLED else avail
        qty = min(n_old, int(budget // (ask * 100 + 1.0)))
        if self.buy(new, qty, tag + "_open"):
            self.n[tag] += 1

    def daily(self):
        if self.prev_close is None or self.today_open is None:
            return
        calls = self.load_chain()
        if not calls:
            return
        did_entry = False
        if self.today_open / self.prev_close - 1 <= self.p["gap"]:
            did_entry = self.entry(calls, "entry")
        today = self.time.date()
        # safety: never hold into expiry (QC would auto-exercise into margined QQQ shares)
        for h in self.holdings():
            if (h.symbol.id.date.date() - today).days <= 30 and self.tradable(h.symbol):
                self.market_order(h.symbol, -int(h.quantity), tag="hard_exit")
                self.n["hard_exit"] += 1
        stock = self.portfolio[self.qqq]
        if stock.invested:
            self.liquidate(self.qqq, tag="exercised_shares")
            self.n["exercised"] += 1
        for h in self.holdings():
            if self.delta.get(h.symbol, 0) >= self.p["harvest_delta"]:
                self.roll(h, calls, "harvest")
        for h in self.holdings():
            if (h.symbol.id.date.date() - today).days <= self.p["forced_dte"]:
                self.roll(h, calls, "forced")
        if not did_entry:
            held = self.holdings()
            low = any(self.delta.get(h.symbol, 1) < self.p["snipe_delta"] for h in held)
            cd = self.last_snipe is None or (today - self.last_snipe).days >= self.p["snipe_cd"]
            if low and cd and self.cash_frac() > self.p["snipe_cash"]:
                if self.entry(calls, "snipe"):
                    self.last_snipe = today
        held = self.holdings()
        if held:
            self.plot("Book", "Positions", len(held))
            self.plot("Book", "Cash%", 100 * self.cash_frac())
            self.plot("Book", "AvgDelta", sum(self.delta.get(h.symbol, 0) for h in held) / len(held))

    def on_end_of_algorithm(self):
        for k, v in self.n.items():
            self.set_runtime_statistic(k, str(v))
        self.set_runtime_statistic("OpenPositions", str(len(self.holdings())))
