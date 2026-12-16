"""Review and report frozen research portfolios independently of live tickets."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from proracle.market_portfolio import score_portfolio


def _date(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc)
    return datetime.fromisoformat(str(value).replace('Z', '+00:00')).astimezone(timezone.utc)


def _short(value):
    return ''.join(c for c in str(value) if c.isalnum() or c == '-')[:8] or 'unknown'


def _comparison(portfolios, latest, config):
    cards = [card for card in portfolios if card['config_id'] == config]
    settled = [(card, latest[card['ticket_id']]['summary']) for card in cards
               if card['ticket_id'] in latest
               and latest[card['ticket_id']]['summary'].get('status') == 'SETTLED']
    excluded = sum(1 for card in cards if card['ticket_id'] in latest
                   and latest[card['ticket_id']]['summary'].get('status') == 'EXCLUDED')
    totals = {name: [0, 0, 0] for name in ('Market', 'All entries', 'Control', 'D+U subset')}
    for card, summary in settled:
        n = len(card['fixture_ids'])
        score = summary['score']
        scores = score['scores']
        values = {'Market': scores['Market'], 'All entries': score['best'], 'Control': score['control_best']}
        subset = ('Market', 'D', 'U', 'D+U')
        if all(name in scores for name in subset):
            values['D+U subset'] = max(scores[name] for name in subset)
        for name, hits in values.items():
            totals[name][0] += hits >= n - 4
            totals[name][1] += hits >= (9 * n + 9) // 10
            totals[name][2] += 1
    lines = [f"Progress: {len(settled)} settled, {excluded} excluded; {len(cards)}/30 frozen.",
             "Cumulative N-4 / 90% (settled cards):"]
    lines.extend(f"{name}: {q}/{denom} / {h}/{denom}" for name, (q, h, denom) in totals.items() if denom)
    return "\n".join(lines)


def _message(result, n, comparison, revision, ticket, config):
    heading = f"Research portfolio {_short(ticket)} | config {_short(config)}"
    if result['status'] == 'EXCLUDED':
        return f"{heading} excluded: {result['reason']}.\n{comparison}"
    score = result['score']
    ordered = sorted(score['scores'].items(), key=lambda item: (-item[1], item[0]))
    ranks = ', '.join(f'{name} {hits}/{n}' for name, hits in ordered)
    delta = score['best'] - score['scores']['Market']
    yes = lambda value: 'yes' if value else 'no'
    return (f"{heading} {'correction' if revision > 1 else 'final'}\n{ranks}\n"
            f"Best vs Market: +{delta}; N-4 ({n-4}): {yes(score['qualified'])}; "
            f"90%: {yes(score['hit90'])}.\n"
            f"Control best: {score['control_best']}/{n}; N-4: {yes(score['control_qualified'])}; "
            f"90%: {yes(score['control_hit90'])}.\n{comparison}")


def run_market_review(store: Any, *, now: datetime, send: Callable[[str], None] | None,
                      dry_run: bool, show: Callable[[str], None] | None = None) -> dict[str, int]:
    counts = dict.fromkeys(('market_portfolios', 'market_settled', 'market_pending', 'market_excluded',
                            'market_revisions', 'market_messages_sent', 'market_not_deployed', 'market_errors'), 0)
    portfolios = store.market_portfolios()
    if portfolios is None:
        counts['market_not_deployed'] = 1
        return counts
    if not portfolios:
        return counts
    if not dry_run and send is None:
        raise ValueError('a real review needs a sender')
    settlements = store.market_settlements()
    messages = store.market_messages()
    if settlements is None or messages is None:
        counts['market_not_deployed'] = 1
        return counts
    latest = {}
    for row in settlements:
        ticket = row['ticket_id']
        if ticket not in latest or row['revision'] > latest[ticket]['revision']:
            latest[ticket] = row
    claimed = {(row['ticket_id'], row['revision']) for row in messages
               if row['state'] in ('SENDING', 'SENT', 'ALERTED')}
    now = _date(now)
    for card in portfolios:
        counts['market_portfolios'] += 1
        try:
            ticket, ids = card['ticket_id'], card['fixture_ids']
            if not ids or len(set(ids)) != len(ids):
                raise ValueError('invalid fixtures')
            legs_by_id = store.experiment_leg_results(ids)
            legs = [legs_by_id[x] for x in ids]
            if any(leg.fixture_id != fixture for fixture, leg in zip(ids, legs)):
                raise ValueError('invalid results')
            frozen = _date(card['frozen_at'])
            kickoffs = [_date(leg.kickoff_at) for leg in legs if leg.kickoff_at is not None]
            if len(kickoffs) != len(ids):
                raise ValueError('missing kickoff')
            deadline = max(kickoffs) + timedelta(days=14)
            if any(kickoff <= frozen for kickoff in kickoffs):
                result = {'status': 'EXCLUDED', 'reason': 'kickoff moved to or before freeze'}
            elif any(leg.kind == 'NONFINAL' and (leg.status or '').upper() == 'CANCELLED' for leg in legs):
                result = {'status': 'EXCLUDED', 'reason': 'a fixture was cancelled'}
            elif any(leg.available_at is not None and _date(leg.available_at) > now for leg in legs):
                counts['market_pending'] += 1
                continue
            elif all(leg.kind == 'FINAL' for leg in legs):
                if any(leg.available_at is None or _date(leg.available_at) > deadline for leg in legs):
                    result = {'status': 'EXCLUDED', 'reason': 'not settled within 14 days'}
                else:
                    mapping = {'HOME_WIN': 'H', 'DRAW': 'D', 'AWAY_WIN': 'A', 'H': 'H', 'D': 'D', 'A': 'A'}
                    outcomes = ''.join(mapping[leg.outcome] for leg in legs)
                    score = score_portfolio(card['portfolio'], outcomes)
                    result = {'status': 'SETTLED', 'score': score}
            elif now > deadline:
                result = {'status': 'EXCLUDED', 'reason': 'not settled within 14 days'}
            else:
                counts['market_pending'] += 1
                continue
            counts['market_' + result['status'].lower()] += 1
            # Result identity includes accepted result IDs and outcomes, including corrections with unchanged score.
            if result['status'] == 'SETTLED':
                key_data = '\n'.join(f'{leg.fixture_id}|{leg.outcome}|{leg.result_id}' for leg in legs)
            else:
                key_data = 'EXCLUDED|' + result['reason']
            key = hashlib.sha256(key_data.encode()).hexdigest()
            previous = latest.get(ticket)
            changed = previous is None or previous['result_key'] != key
            revision = (previous['revision'] + 1 if previous else 1) if changed else previous['revision']
            if changed and not dry_run:
                if not store.append_market_settlement(ticket, revision, key, result):
                    continue
                counts['market_revisions'] += 1
            latest[ticket] = {'ticket_id': ticket, 'revision': revision, 'result_key': key, 'summary': result}
            comparison = _comparison(portfolios, latest, card['config_id'])
            if (ticket, revision) in claimed:
                continue
            text = _message(result, len(ids), comparison, revision, ticket, card['config_id'])
            if dry_run:
                if show is not None:
                    show(text)
                continue
            if not store.record_market_message(ticket, revision, 'SENDING'):
                continue
            claimed.add((ticket, revision))
            try:
                send(text)
            except Exception:
                store.record_market_message(ticket, revision, 'ALERTED')
                counts['market_errors'] += 1
                continue
            store.record_market_message(ticket, revision, 'SENT')
            counts['market_messages_sent'] += 1
        except Exception:  # Per-card isolation; never log stored values or exception text.
            counts['market_errors'] += 1
    return counts
