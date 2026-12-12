"""
Price Alert App
===============
A desktop app that tracks stock and crypto prices, shows live charts,
tracks a portfolio, and pops up alerts when your conditions are met.

Install:   pip install -r requirements.txt
Run:       python app.py           (live prices from Yahoo Finance + CoinGecko)
           python app.py --demo    (simulated prices, no internet needed)
"""

import argparse
import csv
import queue
import sys
import threading
from datetime import datetime

import tkinter as tk
from tkinter import ttk, messagebox

import matplotlib
matplotlib.use("TkAgg")
from matplotlib.figure import Figure
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg

import core

try:                                # optional: real system notifications
    from plyer import notification
except Exception:
    notification = None
try:                                # Windows only: proper beeps
    import winsound
except ImportError:
    winsound = None

GREEN, RED = "#15803d", "#b91c1c"


class App(tk.Tk):
    def __init__(self, source, store, demo=False):
        super().__init__()
        self.source, self.store, self.d = source, store, store.data
        self.title("Price Alert App" + ("   [DEMO – simulated prices]" if demo else ""))
        self.geometry("1150x800")
        self.minsize(950, 650)

        self.quotes, self.histories, self.usd_eur = {}, {}, 0.92
        self.chart_cache = {}           # (symbol, type, currency) -> DataFrame
        self.selected = None            # (symbol, type) shown in the chart
        self.queue = queue.Queue()      # results from background threads
        self.lock = threading.Lock()    # one data request at a time
        self.fetching = self.pending = False
        self.after_id = None
        self.popup_count = 0

        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Treeview", rowheight=24)

        self._build_toolbar()
        self._build_tabs()
        self._load_alert_history()
        self.refresh_tables()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(150, self._poll)
        self.refresh_now()

    # ================================================================ layout

    def _build_toolbar(self):
        bar = ttk.Frame(self, padding=(10, 8))
        bar.pack(fill="x")
        s = self.d["settings"]

        ttk.Label(bar, text="Currency").pack(side="left")
        self.currency_var = tk.StringVar(value=s["currency"])
        cb = ttk.Combobox(bar, textvariable=self.currency_var, values=["USD", "EUR"],
                          width=5, state="readonly")
        cb.pack(side="left", padx=(4, 14))
        cb.bind("<<ComboboxSelected>>", self._on_currency)

        ttk.Label(bar, text="Check every (sec)").pack(side="left")
        self.interval_var = tk.StringVar(value=str(s["interval"]))
        sp = ttk.Spinbox(bar, from_=5, to=3600, increment=5, width=6,
                         textvariable=self.interval_var, command=self._on_interval)
        sp.pack(side="left", padx=(4, 14))
        sp.bind("<Return>", self._on_interval)
        sp.bind("<FocusOut>", self._on_interval)

        self.sound_var = tk.BooleanVar(value=s["sound"])
        ttk.Checkbutton(bar, text="Sound", variable=self.sound_var,
                        command=self._on_sound).pack(side="left", padx=(0, 14))

        ttk.Button(bar, text="⟳ Refresh now", command=self.refresh_now).pack(side="left")
        ttk.Button(bar, text="Daily summary", command=self.show_summary).pack(side="left", padx=6)

        self.status = ttk.Label(bar, text="Starting…", foreground="#555")
        self.status.pack(side="right")

    def _build_tabs(self):
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self._build_dashboard(nb)
        self._build_alerts(nb)
        self._build_portfolio(nb)
        self._build_history(nb)

    # small widget helpers -------------------------------------------------

    def _tree(self, parent, cols, height=8):
        frame = ttk.Frame(parent)
        tree = ttk.Treeview(frame, columns=[c[0] for c in cols], show="headings",
                            height=height)
        for cid, head, width, anchor in cols:
            tree.heading(cid, text=head)
            tree.column(cid, width=width, anchor=anchor)
        sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        tree.tag_configure("up", foreground=GREEN)
        tree.tag_configure("down", foreground=RED)
        tree.tag_configure("fired", background="#fef3c7")
        return frame, tree

    def _entry(self, parent, label, width):
        ttk.Label(parent, text=label).pack(side="left", padx=(0, 3))
        var = tk.StringVar()
        ttk.Entry(parent, textvariable=var, width=width).pack(side="left", padx=(0, 10))
        return var

    def _combo(self, parent, label, values, width, editable=False):
        ttk.Label(parent, text=label).pack(side="left", padx=(0, 3))
        var = tk.StringVar(value=values[0] if values else "")
        cb = ttk.Combobox(parent, textvariable=var, values=values, width=width,
                          state="normal" if editable else "readonly")
        cb.pack(side="left", padx=(0, 10))
        return var, cb

    @staticmethod
    def _sync(tree, rows):
        """Update a Treeview in place (keeps selection and scroll position)."""
        wanted = {r[0] for r in rows}
        for iid in tree.get_children():
            if iid not in wanted:
                tree.delete(iid)
        for i, (iid, values, tags) in enumerate(rows):
            if tree.exists(iid):
                tree.item(iid, values=values, tags=tags)
                tree.move(iid, "", i)
            else:
                tree.insert("", i, iid=iid, values=values, tags=tags)

    # dashboard tab -----------------------------------------------------

    def _build_dashboard(self, nb):
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="  Dashboard  ")

        cols = [("symbol", "Symbol", 110, "w"), ("type", "Type", 70, "w"),
                ("price", "Price", 130, "e"), ("change", "Change", 90, "e"),
                ("high", "Day high", 120, "e"), ("low", "Day low", 120, "e"),
                ("volume", "Volume", 90, "e")]
        frame, self.watch_tree = self._tree(tab, cols, height=7)
        frame.pack(fill="x")
        self.watch_tree.bind("<<TreeviewSelect>>", self._on_select)

        form = ttk.Frame(tab, padding=(0, 8))
        form.pack(fill="x")
        self.w_sym = self._entry(form, "Symbol", 12)
        self.w_type, _ = self._combo(form, "Type", ["stock", "crypto"], 7)
        ttk.Button(form, text="Add", command=self.add_watch).pack(side="left", padx=(0, 4))
        ttk.Button(form, text="Remove selected", command=self.remove_watch).pack(side="left")
        ttk.Label(form, text="Stocks: Yahoo ticker (AAPL, MSFT)   ·   "
                             "Crypto: CoinGecko id (bitcoin, solana)",
                  foreground="#666").pack(side="left", padx=14)

        self.fig = Figure(figsize=(9, 4.4), dpi=100)
        self.canvas = FigureCanvasTkAgg(self.fig, master=tab)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self._chart_msg("Click a symbol above to see its chart")

    # alerts tab --------------------------------------------------------

    def _build_alerts(self, nb):
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="  Alerts  ")

        cols = [("symbol", "Symbol", 110, "w"), ("type", "Type", 70, "w"),
                ("condition", "Condition", 260, "w"), ("now", "Now", 130, "e"),
                ("status", "Status", 100, "center")]
        frame, self.alert_tree = self._tree(tab, cols, height=14)
        frame.pack(fill="both", expand=True)

        form = ttk.Frame(tab, padding=(0, 8))
        form.pack(fill="x")
        self.a_sym, self.a_sym_cb = self._combo(form, "Symbol", [], 11, editable=True)
        self.a_sym_cb.bind("<<ComboboxSelected>>", self._on_alert_symbol)
        self.a_type, _ = self._combo(form, "Type", ["stock", "crypto"], 7)
        self.a_kind, _ = self._combo(form, "Condition", list(core.ALERT_KINDS.values()), 18)
        self.a_val = self._entry(form, "Value", 10)
        ttk.Button(form, text="Add alert", command=self.add_alert).pack(side="left", padx=(0, 4))
        ttk.Button(form, text="Remove", command=self.remove_alert).pack(side="left", padx=(0, 4))
        ttk.Button(form, text="Re-arm", command=self.rearm_alert).pack(side="left")

        ttk.Label(tab, foreground="#666", justify="left", text=(
            "Price levels use the currency selected at the top.   Day move: e.g. 5 = alert "
            "when the price is up or down 5% today.\nRSI: 70+ often means overbought, 30 or "
            "less oversold.   Volume: e.g. 2 = today's volume is twice the 20-day average.\n"
            "Each alert fires once, then re-arms automatically when the condition stops "
            "being true.")).pack(fill="x")

    # portfolio tab -----------------------------------------------------

    def _build_portfolio(self, nb):
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="  Portfolio  ")

        cols = [("symbol", "Symbol", 110, "w"), ("qty", "Quantity", 100, "e"),
                ("cost", "Avg cost", 120, "e"), ("price", "Price", 120, "e"),
                ("value", "Value", 130, "e"), ("pnl", "Profit/Loss", 130, "e"),
                ("pnl_pct", "P/L %", 90, "e")]
        frame, self.port_tree = self._tree(tab, cols, height=12)
        frame.pack(fill="both", expand=True)

        self.total_label = tk.Label(tab, text="", font=("TkDefaultFont", 12, "bold"),
                                    anchor="w")
        self.total_label.pack(fill="x", pady=(8, 0))

        form = ttk.Frame(tab, padding=(0, 8))
        form.pack(fill="x")
        self.p_sym = self._entry(form, "Symbol", 11)
        self.p_type, _ = self._combo(form, "Type", ["stock", "crypto"], 7)
        self.p_qty = self._entry(form, "Quantity", 9)
        self.p_cost = self._entry(form, "Avg cost per unit", 10)
        ttk.Button(form, text="Add holding", command=self.add_holding).pack(side="left", padx=(0, 4))
        ttk.Button(form, text="Remove", command=self.remove_holding).pack(side="left")

    # history tab -------------------------------------------------------

    def _build_history(self, nb):
        tab = ttk.Frame(nb, padding=8)
        nb.add(tab, text="  Alert history  ")
        cols = [("time", "Time", 170, "w"), ("message", "Alert", 700, "w")]
        frame, self.hist_tree = self._tree(tab, cols, height=20)
        frame.pack(fill="both", expand=True)
        ttk.Label(tab, foreground="#666",
                  text=f"Saved to {self.store.alert_log.name}.  Every price check is "
                       f"logged to {self.store.price_log.name} (open it in Excel).").pack(
            fill="x", pady=(6, 0))

    def _load_alert_history(self):
        for ts, msg in reversed(self.store.recent_alerts()):
            self.hist_tree.insert("", "end", values=(ts.replace("T", " "), msg))

    # ================================================================ tables

    def refresh_tables(self):
        self._refresh_watch()
        self._refresh_alerts()
        self._refresh_portfolio()
        self.a_sym_cb["values"] = [w["symbol"] for w in self.d["watchlist"]]

    def _refresh_watch(self):
        rows = []
        for w in self.d["watchlist"]:
            q = self.quotes.get((w["symbol"], w["type"]))
            iid = f'{w["symbol"]}|{w["type"]}'
            if q:
                vals = (w["symbol"], w["type"], core.fmt_money(q.price, q.currency),
                        core.fmt_pct(q.change_pct), core.fmt_money(q.high, q.currency),
                        core.fmt_money(q.low, q.currency), core.fmt_big(q.volume))
                tags = ("up",) if (q.change_pct or 0) >= 0 else ("down",)
            else:
                vals, tags = (w["symbol"], w["type"], "…", "", "", "", ""), ()
            rows.append((iid, vals, tags))
        self._sync(self.watch_tree, rows)

    def _refresh_alerts(self):
        cur = self.d["settings"]["currency"]
        rows = []
        for i, a in enumerate(self.d["alerts"]):
            q = self.quotes.get((a["symbol"], a["type"]))
            now = core.fmt_reading(a["kind"], a.get("reading"), q.currency if q else cur)
            fired = a.get("fired")
            rows.append((f"a{i}", (a["symbol"], a["type"], core.alert_text(a), now,
                                   "🔔 Triggered" if fired else "Watching"),
                         ("fired",) if fired else ()))
        self._sync(self.alert_tree, rows)

    def _refresh_portfolio(self):
        cur = self.d["settings"]["currency"]
        prows, tot = core.portfolio(self.d["holdings"], self.quotes, self.usd_eur, cur)
        rows = []
        for i, r in enumerate(prows):
            c = r["cur"]
            tags = () if r["pnl"] is None else (("up",) if r["pnl"] >= 0 else ("down",))
            rows.append((f"h{i}", (r["symbol"], f'{r["qty"]:g}', core.fmt_money(r["cost"], c),
                                   core.fmt_money(r["price"], c), core.fmt_money(r["value"], c),
                                   core.fmt_money(r["pnl"], c), core.fmt_pct(r["pnl_pct"])),
                         tags))
        self._sync(self.port_tree, rows)
        self.total_label.config(
            text=f'Total value {core.fmt_money(tot["value"], cur)}     '
                 f'Invested {core.fmt_money(tot["cost"], cur)}     '
                 f'Profit/Loss {core.fmt_money(tot["pnl"], cur)} ({core.fmt_pct(tot["pnl_pct"])})',
            fg=GREEN if tot["pnl"] >= 0 else RED)

    # ================================================================ chart

    def _chart_msg(self, text):
        self.fig.clear()
        self.fig.text(0.5, 0.5, text, ha="center", va="center", color="#777", fontsize=11)
        self.canvas.draw_idle()

    def _on_select(self, _event=None):
        sel = self.watch_tree.selection()
        if not sel:
            return
        sym, typ = sel[0].split("|")
        self.selected = (sym, typ)
        cur = self.d["settings"]["currency"]
        if (sym, typ, cur) in self.chart_cache:
            self._draw_chart()
            return
        self._chart_msg(f"Loading {sym} chart…")
        threading.Thread(target=self._history_worker, args=(sym, typ, cur), daemon=True).start()

    def _history_worker(self, sym, typ, cur):
        try:
            with self.lock:
                df = self.source.history(sym, typ, cur)
            self.queue.put(("history", (sym, typ, cur), df, None))
        except Exception as e:
            self.queue.put(("history", (sym, typ, cur), None, str(e)))

    def _on_history(self, key, df, error):
        if (key[0], key[1]) != self.selected:
            return
        if error or df is None or len(df) < 2:
            self._chart_msg(f"Could not load chart for {key[0]}: {error or 'no data'}")
            return
        self.chart_cache[key] = df
        self._draw_chart()

    def _draw_chart(self):
        if not self.selected:
            return
        cur = self.d["settings"]["currency"]
        df = self.chart_cache.get((*self.selected, cur))
        if df is None:
            return
        try:
            core.draw_chart(self.fig, self.selected[0], df, self.d["alerts"],
                            self.quotes.get(self.selected), self.usd_eur, cur)
            self.canvas.draw_idle()
        except Exception as e:
            self._chart_msg(f"Chart error: {e}")

    # ================================================================ data refresh

    def refresh_now(self):
        if self.after_id:
            self.after_cancel(self.after_id)
            self.after_id = None
        if self.fetching:
            self.pending = True        # run again as soon as this one finishes
            return
        self.fetching = True
        self.status.config(text="Updating…")
        items = self.store.all_items()
        cur = self.d["settings"]["currency"]
        need_hist = sorted({(a["symbol"], a["type"]) for a in self.d["alerts"]
                            if a["kind"] in core.NEEDS_HISTORY})
        threading.Thread(target=self._fetch_worker, args=(items, cur, need_hist),
                         daemon=True).start()

    def _fetch_worker(self, items, cur, need_hist):
        """Runs in a background thread so the window never freezes."""
        try:
            with self.lock:
                quotes, errors = self.source.quotes(items, cur)
                fx = self.source.usd_to_eur()
            hists = {}
            for key in need_hist:
                try:
                    with self.lock:
                        hists[key] = self.source.history(key[0], key[1], cur)
                except Exception as e:
                    errors.append(f"{key[0]} history: {e}")
            self.queue.put(("quotes", cur, quotes, hists, fx, errors))
        except Exception as e:
            self.queue.put(("error", str(e)))

    def _poll(self):
        """Handle results from background threads (Tkinter must be used from
        the main thread only)."""
        try:
            while True:
                msg = self.queue.get_nowait()
                if msg[0] == "quotes":
                    self._on_quotes(*msg[1:])
                elif msg[0] == "history":
                    self._on_history(*msg[1:])
                elif msg[0] == "error":
                    self._finish_fetch(f"Error: {msg[1]}")
        except queue.Empty:
            pass
        self.after(150, self._poll)

    def _on_quotes(self, cur, quotes, hists, fx, errors):
        if cur != self.d["settings"]["currency"]:   # currency changed meanwhile
            self._finish_fetch("Updating…")
            return
        self.quotes, self.histories, self.usd_eur = quotes, hists, fx
        if quotes:
            self.store.log_prices(quotes)
        for message, direction in core.check_alerts(self.d["alerts"], quotes, hists, fx):
            self.notify(message, direction)
        self.store.save()
        self.refresh_tables()
        self._draw_chart()

        text = f"Updated {datetime.now():%H:%M:%S}"
        if errors:
            text += f"   ·   ⚠ {len(errors)} problem(s): {errors[0][:70]}"
        self._finish_fetch(text)

    def _finish_fetch(self, text):
        self.fetching = False
        self.status.config(text=text)
        if self.pending:
            self.pending = False
            self.refresh_now()
        else:
            self.after_id = self.after(self._interval() * 1000, self.refresh_now)

    def _interval(self):
        return max(5, int(self.d["settings"].get("interval", 60)))

    # ================================================================ notifications

    def notify(self, message, direction):
        ts = self.store.log_alert(message)
        self.hist_tree.insert("", 0, values=(ts.replace("T", " "), message), tags=(direction,))
        if self.sound_var.get():
            self._beep(direction)
        if notification:
            try:
                notification.notify(title="Price Alert", message=message,
                                    app_name="Price Alert App", timeout=10)
            except Exception:
                pass
        self._popup(message, direction)

    def _beep(self, direction):
        if winsound:   # high beep for up, low beep for down
            freq = 1200 if direction == "up" else 500
            threading.Thread(target=winsound.Beep, args=(freq, 350), daemon=True).start()
        else:
            self.bell()
            if direction == "down":
                self.after(250, self.bell)

    def _popup(self, message, direction):
        win = tk.Toplevel(self)
        win.title("Price Alert")
        win.attributes("-topmost", True)
        win.resizable(False, False)
        color = GREEN if direction == "up" else RED
        tk.Label(win, text="▲" if direction == "up" else "▼", fg=color,
                 font=("TkDefaultFont", 30, "bold")).pack(padx=30, pady=(14, 0))
        tk.Label(win, text=message, font=("TkDefaultFont", 11), wraplength=380,
                 justify="center").pack(padx=24, pady=8)
        ttk.Button(win, text="OK", command=win.destroy).pack(pady=(0, 14))

        win.update_idletasks()   # stack pop-ups in the top-right corner
        x = win.winfo_screenwidth() - win.winfo_width() - 40
        y = 60 + 40 * (self.popup_count % 8)
        win.geometry(f"+{x}+{y}")
        self.popup_count += 1
        win.after(30000, lambda: win.winfo_exists() and win.destroy())

    # ================================================================ daily summary

    def show_summary(self):
        if not self.quotes:
            messagebox.showinfo("Daily summary", "No prices yet – wait for the first update.")
            return
        rows = core.daily_summary(self.quotes)
        win = tk.Toplevel(self)
        win.title(f"Daily summary – {datetime.now():%d %b %Y %H:%M}")
        win.geometry("760x380")

        cols = [("symbol", "Symbol", 110, "w"), ("open", "Open / 24h ago", 130, "e"),
                ("high", "High", 120, "e"), ("low", "Low", 120, "e"),
                ("price", "Now", 120, "e"), ("change", "Change", 90, "e")]
        frame, tree = self._tree(win, cols, height=10)
        frame.pack(fill="both", expand=True, padx=10, pady=10)
        for q in rows:
            c = q.currency
            tree.insert("", "end", tags=("up",) if (q.change_pct or 0) >= 0 else ("down",),
                        values=(q.symbol, core.fmt_money(q.open, c), core.fmt_money(q.high, c),
                                core.fmt_money(q.low, c), core.fmt_money(q.price, c),
                                core.fmt_pct(q.change_pct)))

        best, worst = rows[0], rows[-1]
        ttk.Label(win, text=f"Best: {best.symbol} {core.fmt_pct(best.change_pct)}     "
                            f"Worst: {worst.symbol} {core.fmt_pct(worst.change_pct)}",
                  font=("TkDefaultFont", 11, "bold")).pack(anchor="w", padx=10)

        def export():
            path = core.BASE_DIR / f"summary_{datetime.now():%Y-%m-%d_%H%M}.csv"
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["symbol", "type", "open", "high", "low", "price",
                            "change_pct", "currency"])
                for q in rows:
                    w.writerow([q.symbol, q.type, q.open, q.high, q.low, q.price,
                                q.change_pct, q.currency])
            messagebox.showinfo("Exported", f"Saved {path.name}", parent=win)

        ttk.Button(win, text="Export to CSV", command=export).pack(anchor="e", padx=10, pady=8)

    # ================================================================ user actions

    @staticmethod
    def _norm(sym, typ):
        sym = sym.strip()
        return sym.upper() if typ == "stock" else sym.lower().replace(" ", "-")

    def add_watch(self):
        typ = self.w_type.get()
        sym = self._norm(self.w_sym.get(), typ)
        if not sym:
            return
        if any(w["symbol"] == sym and w["type"] == typ for w in self.d["watchlist"]):
            messagebox.showinfo("Already added", f"{sym} is already in your watchlist.")
            return
        self.d["watchlist"].append({"symbol": sym, "type": typ})
        self.w_sym.set("")
        self._changed()

    def remove_watch(self):
        for iid in self.watch_tree.selection():
            sym, typ = iid.split("|")
            self.d["watchlist"] = [w for w in self.d["watchlist"]
                                   if not (w["symbol"] == sym and w["type"] == typ)]
            if self.selected == (sym, typ):
                self.selected = None
                self._chart_msg("Click a symbol above to see its chart")
        self._changed(fetch=False)

    def _on_alert_symbol(self, _event=None):
        for w in self.d["watchlist"]:
            if w["symbol"] == self.a_sym.get():
                self.a_type.set(w["type"])

    def add_alert(self):
        typ = self.a_type.get()
        sym = self._norm(self.a_sym.get(), typ)
        kind = core.LABEL_TO_KIND[self.a_kind.get()]
        try:
            value = float(self.a_val.get())
        except ValueError:
            messagebox.showerror("Invalid value", "Enter a number, e.g. 200 or 5.")
            return
        if not sym:
            messagebox.showerror("Missing symbol", "Enter or pick a symbol.")
            return
        alert = {"symbol": sym, "type": typ, "kind": kind, "value": value}
        if kind in ("price_above", "price_below"):
            alert["currency"] = self.d["settings"]["currency"]
        self.d["alerts"].append(alert)
        self.a_val.set("")
        self._changed()

    def _selected_indexes(self, tree):
        return sorted((int(iid[1:]) for iid in tree.selection()), reverse=True)

    def remove_alert(self):
        for i in self._selected_indexes(self.alert_tree):
            del self.d["alerts"][i]
        self._changed(fetch=False)

    def rearm_alert(self):
        for i in self._selected_indexes(self.alert_tree):
            self.d["alerts"][i]["fired"] = False
        self._changed(fetch=False)

    def add_holding(self):
        typ = self.p_type.get()
        sym = self._norm(self.p_sym.get(), typ)
        try:
            qty, cost = float(self.p_qty.get()), float(self.p_cost.get())
            assert qty > 0 and cost >= 0
        except (ValueError, AssertionError):
            messagebox.showerror("Invalid input", "Quantity must be > 0 and cost a number.")
            return
        if not sym:
            return
        self.d["holdings"].append({"symbol": sym, "type": typ, "qty": qty, "cost": cost,
                                   "currency": self.d["settings"]["currency"]})
        for v in (self.p_sym, self.p_qty, self.p_cost):
            v.set("")
        self._changed()

    def remove_holding(self):
        for i in self._selected_indexes(self.port_tree):
            del self.d["holdings"][i]
        self._changed(fetch=False)

    def _changed(self, fetch=True):
        self.store.save()
        self.refresh_tables()
        self._draw_chart()
        if fetch:
            self.refresh_now()

    # settings ----------------------------------------------------------

    def _on_currency(self, _event=None):
        self.d["settings"]["currency"] = self.currency_var.get()
        self.store.save()
        self.quotes = {}
        for a in self.d["alerts"]:
            a.pop("reading", None)
        self.refresh_tables()
        if self.selected:
            self._on_select()
        self.refresh_now()

    def _on_interval(self, _event=None):
        try:
            value = max(5, min(3600, int(float(self.interval_var.get()))))
        except ValueError:
            value = self._interval()
        self.interval_var.set(str(value))
        if value != self.d["settings"]["interval"]:
            self.d["settings"]["interval"] = value
            self.store.save()
            if not self.fetching:
                self.refresh_now()

    def _on_sound(self):
        self.d["settings"]["sound"] = self.sound_var.get()
        self.store.save()

    def _on_close(self):
        self.store.save()
        self.destroy()


def main():
    parser = argparse.ArgumentParser(description="Stock & crypto price alert app")
    parser.add_argument("--demo", action="store_true",
                        help="use simulated prices (no internet needed)")
    args = parser.parse_args()

    if args.demo:
        source, store = core.DemoSource(), core.Store("demo_data")
        if store.is_new:                       # fast updates for demos
            store.data["settings"]["interval"] = 5
            store.save()
    else:
        try:
            source = core.LiveSource()
        except ImportError:
            print("yfinance is not installed. Run:  pip install -r requirements.txt\n"
                  "Or try the offline demo:      python app.py --demo")
            sys.exit(1)
        store = core.Store("app_data")

    App(source, store, demo=args.demo).mainloop()


if __name__ == "__main__":
    main()
