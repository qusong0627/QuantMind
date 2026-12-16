"""TopK 轮动：按目标名单差集换仓，零表示不限制跌出榜单的替换数。"""

import copy
import math

import pandas as pd
from qlib.backtest.decision import Order, TradeDecisionWO
from qlib.contrib.strategy.order_generator import OrderGenWOInteract
from qlib.contrib.strategy.signal_strategy import TopkDropoutStrategy


def select_holdings(score, current, topk, n_drop, can_buy=None):
    """在有效股票池内排名。买入限制只过滤新票，不能因此卖掉榜内持仓。"""
    held = set(current.get_stock_list()) if current is not None else set()
    ranked = score.dropna().sort_values(ascending=False, kind="stable")
    target = []
    for symbol in ranked.index:
        if symbol in held or can_buy is None or can_buy(symbol):
            target.append(symbol)
            if len(target) == topk:
                break
    if not n_drop or not held:
        return target

    # 正数只限制主动换股。已被股票池、基本面等硬过滤剔除的股票不能留仓。
    eligible = [s for s in ranked.index if s in held]
    keep = eligible[: max(0, len(eligible) - n_drop)]
    keep.extend(s for s in target if s in held and s not in keep)
    additions = [s for s in target if s not in held]
    return (keep + additions)[:topk]


class RankedTopkStrategy(TopkDropoutStrategy):
    """n_drop=0 时只对进出榜的股票下单。正数仍使用 Qlib 的轮换上限。"""

    def generate_trade_decision(self, execute_result=None):
        if self.n_drop != 0:
            return super().generate_trade_decision(execute_result)

        calendar = self.trade_calendar
        step = calendar.get_trade_step()
        start, end = calendar.get_step_time(step)
        prev_start, prev_end = calendar.get_step_time(step, shift=1)
        score = self.signal.get_signal(start_time=prev_start, end_time=prev_end)
        if isinstance(score, pd.DataFrame):
            score = score.iloc[:, 0] if score.shape[1] else None
        if score is None or score.dropna().empty:
            return TradeDecisionWO([], self)

        exchange = self.trade_exchange
        times = {"start_time": start, "end_time": end}

        def tradable(symbol, direction):
            return exchange.is_stock_tradable(
                stock_id=symbol,
                direction=None if self.forbid_all_trade_at_limit else direction,
                **times,
            )

        position = copy.deepcopy(self.trade_position)
        held = position.get_stock_list()
        target = select_holdings(
            score,
            position,
            self.topk,
            0,
            can_buy=lambda s: tradable(s, Order.BUY),
        )
        # 和 Qlib 一样在持仓副本上试算卖出，计入费用、停牌和最短持有期。
        orders = []
        cash = position.get_cash()
        for symbol in held:
            if symbol in target or not tradable(symbol, Order.SELL):
                continue
            if (
                position.get_stock_count(symbol, bar=calendar.get_freq())
                < self.hold_thresh
            ):
                continue
            order = Order(
                stock_id=symbol,
                amount=position.get_stock_amount(symbol),
                direction=Order.SELL,
                **times,
            )
            if not exchange.check_order(order):
                continue
            value, cost, _ = exchange.deal_order(order, position=position)
            if value > 0:
                cash += value - cost
                orders.append(order)

        # 未成交的卖单仍占名额。保留股不做等权再平衡。
        slots = max(0, self.topk - len(position.get_stock_list()))
        additions = [s for s in target if s not in held][:slots]
        if additions and cash > 0:
            budget = cash * self.risk_degree / len(additions)
            for symbol in additions:
                price = exchange.get_deal_price(
                    stock_id=symbol, direction=Order.BUY, **times
                )
                if not price or not math.isfinite(price) or price <= 0:
                    continue
                factor = exchange.get_factor(stock_id=symbol, **times)
                amount = exchange.round_amount_by_trade_unit(budget / price, factor)
                if amount > 0:
                    orders.append(
                        Order(
                            stock_id=symbol, amount=amount, direction=Order.BUY, **times
                        )
                    )
        return TradeDecisionWO(orders, self)


class RotationOrderGenerator(OrderGenWOInteract):
    """动态模板只在建仓、风控仓位变化时重新配权，普通轮动保留榜内股数。"""

    previous_exposure = None

    def generate_order_list_from_target_weight_position(
        self, current, trade_exchange, target_weight_position, risk_degree, **times
    ):
        previous = self.previous_exposure
        self.previous_exposure = risk_degree
        amounts = current.get_stock_amount_dict()
        if (
            not amounts
            or not target_weight_position
            or (previous is not None and previous != risk_degree)
        ):
            return super().generate_order_list_from_target_weight_position(
                current=current,
                trade_exchange=trade_exchange,
                target_weight_position=target_weight_position,
                risk_degree=risk_degree,
                **times,
            )

        start, end = times["trade_start_time"], times["trade_end_time"]
        target = {
            s: qty
            for s, qty in amounts.items()
            if s in target_weight_position
            or not trade_exchange.is_stock_tradable(
                stock_id=s, start_time=start, end_time=end
            )
        }
        free = max(0, len(target_weight_position) - len(target))
        additions = [s for s in target_weight_position if s not in amounts][:free]
        if additions:
            invested = sum(
                qty * current.get_stock_price(s) for s, qty in target.items()
            )
            budget = max(0, current.calculate_value() * risk_degree - invested)
            for symbol in additions:
                price = trade_exchange.get_close(
                    symbol,
                    start_time=times["pred_start_time"],
                    end_time=times["pred_end_time"],
                )
                if price and price > 0 and math.isfinite(price):
                    target[symbol] = budget / len(additions) / price
        return trade_exchange.generate_order_for_target_amount_position(
            target_position=target,
            current_position=amounts,
            start_time=start,
            end_time=end,
        )
