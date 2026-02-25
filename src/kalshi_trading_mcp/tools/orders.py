"""Order tools: prepare, confirm, cancel, resting orders, and edge re-evaluation."""
import logging
from datetime import datetime, timezone

from kalshi_trading_mcp.server import mcp, get_client, get_safety_manager, get_config
from kalshi_trading_mcp.tools.weather import _analyze_opportunity_internal

logger = logging.getLogger(__name__)


@mcp.tool
def kalshi_prepare_order(
    ticker: str,
    side: str,
    count: int,
    price_cents: int,
    action: str = "buy",
    analysis_summary: str = None
) -> dict:
    """
    Prepare an order for review (does NOT execute yet).

    Creates a pending order that must be confirmed with kalshi_confirm_order.

    Args:
        ticker: Market ticker
        side: 'yes' or 'no'
        count: Number of contracts
        price_cents: Price per contract (1-99)
        action: 'buy' (new position) or 'sell' (close position). Default: 'buy'
        analysis_summary: Why this trade (for audit log)

    To CLOSE a position:
        - If you hold NO contracts (negative position), use action='sell', side='no'
        - If you hold YES contracts (positive position), use action='sell', side='yes'
    """
    safety = get_safety_manager()
    client = get_client()

    side = side.lower()
    if side not in ('yes', 'no'):
        return {"error": "Side must be 'yes' or 'no'"}

    action = action.lower()
    if action not in ('buy', 'sell'):
        return {"error": "Action must be 'buy' or 'sell'"}

    if not (1 <= price_cents <= 99):
        return {"error": "Price must be between 1 and 99 cents"}

    if count < 1:
        return {"error": "Count must be at least 1"}

    # Hard rule: NO side ONLY for weather markets (buy direction)
    config = get_config()
    if config.NO_ONLY_STRATEGY and action == 'buy' and side == 'yes' and ('KXHIGH' in ticker.upper() or 'KXLOW' in ticker.upper()):
        return {
            "error": "BLOCKED: YES buys on weather markets are disabled (NO-only strategy). "
                     "Set NO_ONLY_STRATEGY=false to enable.",
            "rule": "NO side ONLY"
        }

    # Hard rule: Never self-liquidate winners (bid >90c -> wait for settlement)
    if action == 'sell' and price_cents > 90 and ('KXHIGH' in ticker.upper() or 'KXLOW' in ticker.upper()):
        return {
            "error": f"BLOCKED: Cannot sell weather position at {price_cents}c (>90c). "
                     "This is a near-certain winner - wait for settlement at 100c.",
            "rule": "Never self-liquidate winners (bid >90c)"
        }

    # Safety check
    safety_check = safety.check_order(
        ticker=ticker, side=side, count=count,
        price_cents=price_cents, client=client, action=action
    )

    if not safety_check['allowed']:
        return {
            "error": "Order blocked by safety controls",
            "reason": safety_check['reason'],
            "limits": safety_check.get('limits', {})
        }

    market = client.get_market(ticker)
    if not market:
        return {"error": f"Market {ticker} not found"}

    total_cost = count * price_cents / 100
    max_profit = count * (100 - price_cents) / 100

    # Attach real forecast edge data for the feedback loop
    forecast_edge = None
    forecast_probability = None
    market_probability = None
    if action == 'buy' and ('KXHIGH' in ticker.upper() or 'KXLOW' in ticker.upper()):
        try:
            analysis = _analyze_opportunity_internal(ticker)
            if "analysis" in analysis:
                forecast_edge = analysis["analysis"].get("edge")
                forecast_probability = analysis["analysis"].get("our_probability")
                market_probability = analysis["analysis"].get("market_implied")
        except Exception as e:
            logger.warning(f"Could not get analysis for edge logging: {e}")

    confirmation_id = safety.create_pending_order(
        ticker=ticker, side=side, count=count, price_cents=price_cents,
        action=action, analysis_summary=analysis_summary,
        forecast_edge=forecast_edge, forecast_probability=forecast_probability,
        market_probability=market_probability
    )

    if action == 'sell':
        order_preview = {
            "ticker": ticker, "market_title": market.title,
            "action": "SELL", "side": side.upper(),
            "count": count, "price_cents": price_cents,
            "expected_proceeds": f"${total_cost:.2f}",
            "note": "SELL order - closing existing position"
        }
    else:
        order_preview = {
            "ticker": ticker, "market_title": market.title,
            "action": "BUY", "side": side.upper(),
            "count": count, "price_cents": price_cents,
            "total_cost": f"${total_cost:.2f}",
            "max_profit": f"${max_profit:.2f}"
        }

    return {
        "status": "PENDING_CONFIRMATION",
        "confirmation_id": confirmation_id,
        "order_preview": order_preview,
        "safety": {
            "daily_remaining": safety_check.get('daily_remaining'),
            "position_remaining": safety_check.get('position_remaining')
        },
        "next_step": "Call kalshi_confirm_order with this confirmation_id to execute"
    }


@mcp.tool
def kalshi_confirm_order(confirmation_id: str, confirm: bool = True) -> dict:
    """
    Confirm and execute a prepared order.

    Args:
        confirmation_id: The ID from kalshi_prepare_order
        confirm: True to execute, False to cancel
    """
    safety = get_safety_manager()
    client = get_client()

    pending = safety.get_pending_order(confirmation_id)
    if not pending:
        return {"error": f"No pending order with id {confirmation_id}"}

    if not confirm:
        safety.cancel_pending_order(confirmation_id)
        return {"status": "CANCELLED", "message": "Order cancelled"}

    try:
        action = pending.get('action', 'buy')
        order_params = {
            'ticker': pending['ticker'], 'side': pending['side'],
            'action': action, 'count': pending['count'], 'order_type': 'limit'
        }

        if pending['side'] == 'yes':
            order_params['yes_price'] = pending['price_cents']
        else:
            order_params['no_price'] = pending['price_cents']

        logger.info(f"Executing order: {action.upper()} {pending['side'].upper()} {pending['count']}x @ {pending['price_cents']}c")
        result = client.place_order(**order_params)

        if result:
            safety.log_executed_trade(confirmation_id, result.order_id, pending, result, client)
            return {
                "status": "EXECUTED",
                "order_id": result.order_id,
                "ticker": result.ticker,
                "side": result.side,
                "count": result.count,
                "price_cents": result.price,
                "filled": result.filled_count,
                "remaining": result.remaining_count
            }
        else:
            return {"error": "Order placement failed"}

    except Exception as e:
        safety.log_failed_trade(confirmation_id, str(e))
        return {"error": f"Order execution failed: {e}"}


@mcp.tool
def kalshi_cancel_order(order_id: str) -> dict:
    """
    Cancel an existing resting order.

    Args:
        order_id: Kalshi order ID
    """
    client = get_client()
    success = client.cancel_order(order_id)

    if success:
        return {"status": "CANCELLED", "order_id": order_id}
    else:
        return {"error": "Failed to cancel order", "order_id": order_id}


@mcp.tool
def kalshi_resting_orders(weather_only: bool = True) -> dict:
    """
    List all resting (unfilled) orders with age information.

    Use this to find stale orders that should be cancelled.
    Orders older than 2 hours are likely stale -- the forecast has shifted.

    Args:
        weather_only: If True, only return weather orders (KXHIGH/KXLOW tickers). Default True.
    """
    client = get_client()
    orders = client.get_orders(status='resting')

    now = datetime.now(timezone.utc)
    formatted = []

    for o in orders:
        ticker = o.get('ticker', '')

        if weather_only and not ('KXHIGH' in ticker or 'KXLOW' in ticker):
            continue

        created_str = o.get('created_time', '')
        age_minutes = None
        if created_str:
            try:
                created = datetime.fromisoformat(created_str.replace('Z', '+00:00'))
                age_minutes = round((now - created).total_seconds() / 60)
            except (ValueError, TypeError):
                pass

        order_side = o.get('side', '')
        if order_side == 'no':
            price = o.get('no_price') or (100 - (o.get('yes_price') or 0))
        else:
            price = o.get('yes_price') or (100 - (o.get('no_price') or 0))

        formatted.append({
            "order_id": o.get('order_id'),
            "ticker": ticker,
            "side": order_side,
            "action": o.get('action', 'buy'),
            "price_cents": price,
            "remaining_count": o.get('remaining_count', 0),
            "filled_count": o.get('fill_count') or o.get('filled_count', 0),
            "created_time": created_str,
            "age_minutes": age_minutes,
            "is_stale": age_minutes is not None and age_minutes >= 120,
        })

    formatted.sort(key=lambda x: x.get('age_minutes') or 0, reverse=True)
    stale_count = sum(1 for o in formatted if o.get('is_stale'))

    return {
        "resting_orders": formatted,
        "total_count": len(formatted),
        "stale_count": stale_count,
        "stale_threshold_minutes": 120,
        "note": f"{stale_count} stale orders (>2hr) should be cancelled" if stale_count > 0 else "No stale orders"
    }


@mcp.tool
def kalshi_reevaluate_resting_orders() -> dict:
    """
    Re-evaluate all resting weather orders for edge degradation.

    For each resting order, re-runs the full analysis to check if the
    edge that justified the order still exists. Recommends cancellation
    if edge has degraded below minimum or conditions have changed.

    Returns recommendations only -- the agent executes cancellations.
    """
    client = get_client()
    config = get_config()
    orders = client.get_orders(status='resting')
    min_edge = config.WEATHER_MIN_EDGE

    now = datetime.now(timezone.utc)
    evaluations = []

    for o in orders:
        ticker = o.get('ticker', '')

        if not ('KXHIGH' in ticker or 'KXLOW' in ticker):
            continue

        order_side = o.get('side', '')
        order_id = o.get('order_id', '')
        if order_side == 'no':
            price = o.get('no_price') or (100 - (o.get('yes_price') or 0))
        else:
            price = o.get('yes_price') or (100 - (o.get('no_price') or 0))
        remaining = o.get('remaining_count', 0)

        created_str = o.get('created_time', '')
        age_minutes = None
        if created_str:
            try:
                created = datetime.fromisoformat(created_str.replace('Z', '+00:00'))
                age_minutes = round((now - created).total_seconds() / 60)
            except (ValueError, TypeError):
                pass

        try:
            analysis = _analyze_opportunity_internal(ticker)
            if "error" in analysis or "analysis" not in analysis:
                evaluations.append({
                    "order_id": order_id, "ticker": ticker, "action": "KEEP",
                    "reason": f"Could not re-analyze: {analysis.get('error', 'unknown')}",
                    "age_minutes": age_minutes
                })
                continue

            a = analysis["analysis"]
            current_net_edge = a.get("net_edge", 0)
            current_rec = a.get("recommendation", "")
            current_side = a.get("side", "")
            no_win_prob = a.get("no_win_prob")

            action = "KEEP"
            reasons = []

            if current_rec == "PASS":
                action = "CANCEL"
                reasons.append(f"Recommendation now PASS: {a.get('reason', '')}")

            if current_net_edge < min_edge and current_rec != "CAUTION":
                action = "CANCEL"
                reasons.append(f"Net edge degraded to {current_net_edge:.1%} (min {min_edge:.0%})")

            if no_win_prob is not None and no_win_prob < 0.50:
                action = "CANCEL"
                reasons.append(f"NO win prob dropped to {no_win_prob:.0%} (<50%)")

            if order_side == 'no' and current_side == 'YES':
                action = "CANCEL"
                reasons.append("Edge flipped to YES side")

            evaluations.append({
                "order_id": order_id, "ticker": ticker, "side": order_side,
                "price_cents": price, "remaining_count": remaining,
                "age_minutes": age_minutes, "current_net_edge": round(current_net_edge, 3),
                "current_recommendation": current_rec,
                "no_win_prob": round(no_win_prob, 3) if no_win_prob is not None else None,
                "action": action,
                "reason": "; ".join(reasons) if reasons else "Edge still valid"
            })

        except Exception as e:
            evaluations.append({
                "order_id": order_id, "ticker": ticker, "action": "KEEP",
                "reason": f"Analysis error: {e}", "age_minutes": age_minutes
            })

    cancel_count = sum(1 for e in evaluations if e["action"] == "CANCEL")

    return {
        "evaluations": evaluations,
        "total_evaluated": len(evaluations),
        "cancel_recommended": cancel_count,
        "keep_count": len(evaluations) - cancel_count,
        "note": f"{cancel_count} orders recommended for cancellation" if cancel_count > 0 else "All resting orders still have valid edge"
    }
