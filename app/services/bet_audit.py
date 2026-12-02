"""Read-only explanation of archived decisions and their verified outcomes."""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from datetime import timedelta
from html import escape
from pathlib import Path
from statistics import mean

from app.services.conservative_totals import verified_result
from app.services.daily_match_registry import parse_time, write_json
from app.services.fixture_identity import same_team_identity
from app.services.totals_loss_review import closing_price_change

REPORT = Path(".data/exports/latest-bet-audit.json")
IDENTITY = ("created_at", "kickoff", "home", "away")


def audit(history, state, closing, now):
    trials, results = defaultdict(list), defaultdict(list)
    for row in history.get("priced_totals_trials", []):
        trials[row["id"]].append(row)
    for row in history.get("results", {}).values():
        for provider, sid in (row.get("provider_ids") or {}).items():
            results[provider, str(sid)].append(row)

    cases = []
    review = history.get("totals_loss_review") or {}
    for key, decision in review.get("decisions", {}).items():
        pick = decision["pick"]
        matches = [
            row for row in trials[key] if row.get("protocol") == "priced-totals-v1"
            and row.get("validation_cohort_id") == review.get("source_cohort")
            and row.get("model_hash") == review.get("source_model_hash")
            and all(row.get(field) == decision.get(field) for field in IDENTITY)
        ]
        row = matches[0] if len(matches) == 1 else {}
        original = (row.get("picks") or {}).get("opponent") or {}
        line = next((line for line in row.get("lines", []) if line["point"] == pick["point"]), {})
        receipt = closing.get(key + "|opponent") or {}
        clv = closing_price_change(decision, receipt)
        result = {"status": "pending", "reason": row.get("resolution_reason") or
                  ("awaiting_verified_score" if row else "missing_or_ambiguous_source")}
        if row and verified_result(row, now):
            total = row["total"]
            delta = (total - pick["point"]) * (1 if pick["side"] == "over" else -1)
            ids = row["result_evidence"]["provider_ids"]
            kickoff = parse_time(row["kickoff"])
            resolved = parse_time(row["resolved_at"])
            scores = {
                (r["hg"], r["ag"])
                for provider, values in ids.items() for r in results[provider, str(values[0])]
                if not r.get("conflict") and (start := parse_time(r.get("kickoff")))
                and abs(start - kickoff) <= timedelta(minutes=15)
                and (seen := parse_time(r.get("observed_at"))) and kickoff < seen <= resolved
                and same_team_identity(row["home"], [r["home"]])
                and same_team_identity(row["away"], [r["away"]])
            }
            result = {
                "status": "won" if delta > 0 else "lost" if delta < 0 else "push",
                "total": total, "score": list(next(iter(scores))) if len(scores) == 1
                and sum(next(iter(scores))) == total else None,
                "settled_at": row["resolved_at"], "provider_ids": ids,
                "pnl": round(pick["odds"] - 1, 4) if delta > 0 else -1 if delta < 0 else 0,
            }
        reference = pick.get("reference_probability")
        evidence = row.get("evidence") or {}
        model = original.get("p")
        cases.append({
            "group": "paper_selected" if pick["reason"] == "selected" else "paper_rejected",
            "id": key, "home": decision["home"], "away": decision["away"], "league": row.get("league"),
            "kickoff": decision["kickoff"],
            "before": {"created_at": decision["created_at"], "rates": row.get("rates"), "evidence": evidence,
                       "context": row.get("provenance"), "line": line, "calibration": row.get("calibration"),
                       "model_hash": row.get("model_hash"), "pipeline_hash": row.get("pipeline_hash")},
            "decision": {"market": "totals", **pick, "model": "opponent", "model_probability": model,
                         "forward_price_gate": decision.get("price_gate"),
                         "push_probability": original.get("push"), "model_ev": original.get("ev"),
                         "break_even": 1 / pick["odds"],
                         "reference_ev": (reference * pick["odds"] - 1) * (1 - (original.get("push") or 0))
                         if reference is not None else None,
                         "quote_at": original.get("quote_observed_at"),
                         "selection_rule": "max_model_ev_after_3pct_floor_and_odds_band_then_reference_50pct"},
            "after": {**result, "closing": {"odds": receipt.get("reference_price"),
                      "observed_at": receipt.get("reference_at"), "clv_pct": clv} if clv is not None else None},
        })

    for key, group in (("bets", "published"), ("shadow_bets", "shadow")):
        for row in state.get(key, []):
            settlement = row.get("settlement") or {}
            source = row.get("source_summary") or {}
            cutoff = parse_time(row.get("published_at"))
            kickoff = parse_time(row.get("commence_time"))
            price_at = parse_time(source.get("daily_price_observed_at"))
            verified_quotes = []
            unverified_quotes = 0
            for quote in row.get("raw_bucket_offers") or []:
                stamp = parse_time((quote.get("metadata") or {}).get("fetched_at_utc"))
                if cutoff and kickoff and stamp and stamp <= cutoff < kickoff:
                    verified_quotes.append({
                        **{k: quote.get(k) for k in ("bookmaker", "source", "selection", "point", "price")},
                        "observed_at": stamp.isoformat(),
                    })
                else:
                    unverified_quotes += 1
            odds = row.get("odds")
            cases.append({
                "group": group, "id": row.get("prediction_id") or row.get("fingerprint"),
                "home": row.get("home_team"), "away": row.get("away_team"), "league": row.get("league_name"),
                "kickoff": row.get("commence_time"),
                "before": {"created_at": row.get("published_at"), "expected_home": row.get("expected_home"),
                           "expected_away": row.get("expected_away"), "context": {
                               k: source[k] for k in ("context_source", "context_sources", "home_recent_count",
                                                      "away_recent_count", "daily_context_observed_at") if k in source
                           }, "quotes": verified_quotes, "unverified_quote_count": unverified_quotes,
                           "analysis": row.get("analysis"),
                           "selection_price_chronology_verified": bool(cutoff and kickoff and price_at
                                                                        and price_at <= cutoff < kickoff)},
                "decision": {"market": row.get("family"), "side": row.get("selection"), "point": row.get("point"),
                             "book": row.get("bookmaker"), "odds": odds,
                             "break_even": 1 / odds if isinstance(odds, (int, float)) and odds > 1 else None,
                             "model_probability": row.get("model_probability"),
                             "adjusted_probability": row.get("adjusted_probability"),
                             "market_probability": row.get("market_probability"), "ev_pct": row.get("ev_pct"),
                             "reason": row.get("reasons"), "quote_at": source.get("daily_price_observed_at"),
                             "telegram_sent": row.get("telegram_sent")},
                "after": {"status": settlement.get("outcome") or row.get("status"), "source": settlement.get("source"),
                          "score": [settlement.get(k) for k in ("final_home_goals", "final_away_goals")]
                          if all(settlement.get(k) is not None for k in ("final_home_goals", "final_away_goals"))
                          else None, "pnl": settlement.get("pnl"), "settled_at": settlement.get("settled_at"),
                          "note": settlement.get("note")},
            })

    groups = defaultdict(list)
    for case in cases:
        groups[case["group"]].append(case)
    selected = groups["paper_selected"]
    diagnostics = {
        "reference_ev_negative": metrics(c for c in selected if c["decision"]["reference_ev"] is not None
                                         and c["decision"]["reference_ev"] < 0),
        "reference_ev_nonnegative": metrics(c for c in selected if c["decision"]["reference_ev"] is not None
                                            and c["decision"]["reference_ev"] >= 0),
        "over": metrics(c for c in selected if c["decision"]["side"] == "over"),
        "under": metrics(c for c in selected if c["decision"]["side"] == "under"),
    }
    published_markets = defaultdict(list)
    for case in groups.get("published", []):
        published_markets[case["decision"]["market"] or "unknown"].append(case)
    return {"created_at": now.isoformat(), "groups": {name: metrics(rows) for name, rows in groups.items()},
            "paper_cohort": review.get("source_cohort"), "paper_diagnostics": diagnostics,
            "published_markets": {
                market: {**metrics(rows), "paired_calibration": paired_calibration(rows)}
                for market, rows in published_markets.items()
            },
            "cases": sorted(cases, key=lambda row: parse_time(row["kickoff"]) or now, reverse=True)}


def paired_calibration(rows):
    pairs = []
    for row in rows:
        outcome = row["after"]["status"]
        pick = row["decision"]
        model, market = pick.get("adjusted_probability"), pick.get("market_probability")
        if outcome in {"won", "lost"} and all(
            isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value <= 1
            for value in (model, market)
        ):
            pairs.append((model, market, int(outcome == "won")))
    if not pairs:
        return {"decisive_count": 0}
    return {
        "decisive_count": len(pairs), "model_mean": mean(p for p, _, _ in pairs),
        "market_mean": mean(p for _, p, _ in pairs), "win_rate": mean(y for _, _, y in pairs),
        "model_brier": mean((p - y) ** 2 for p, _, y in pairs),
        "market_brier": mean((p - y) ** 2 for _, p, y in pairs),
    }


def metrics(rows):
    rows = list(rows)
    counts = Counter(c["after"]["status"] or "unknown" for c in rows)
    settled = [c for c in rows if isinstance(c["after"].get("pnl"), (int, float))]
    prices = [c["decision"]["odds"] for c in settled if isinstance(c["decision"]["odds"], (int, float))]
    pnl = sum(c["after"]["pnl"] for c in settled)
    paper = bool(rows) and rows[0]["group"].startswith("paper_")
    closing = [c["after"]["closing"]["clv_pct"] for c in settled if c["after"].get("closing")]
    return {"count": len(rows), "outcomes": dict(counts), "settled": len(settled), "pnl": round(pnl, 4),
            "roi_pct": round(100 * pnl / len(settled), 4) if paper and settled else None,
            "closing_measured": len(closing), "mean_clv_pct": round(mean(closing), 4) if closing else None,
            "average_odds": round(mean(prices), 4) if prices else None}


GROUPS = {"published": "Журнал публикаций", "shadow": "Теневые прогнозы",
          "paper_selected": "Тестовый фильтр тоталов", "paper_rejected": "Отклонены фильтром тоталов"}
OUTCOMES = {"won": "Победа", "lost": "Поражение", "push": "Возврат", "pending": "Ожидает результата",
            "shadow_pending": "Ожидает результата", "half_won": "Половина выигрыша",
            "half_lost": "Половина проигрыша", "void": "Аннулировано"}


def render(report):
    def format_value(value):
        return escape(str(value)) if value is not None else "—"

    def pct(value, scale=1):
        return f"{value * scale:.1f}%" if isinstance(value, (int, float)) else "—"

    def count_line(data):
        counts = " · ".join(f"{OUTCOMES.get(k, format_value(k))} {v}" for k, v in data["outcomes"].items())
        roi = f" · ROI {data['roi_pct']:+.2f}%" if data.get("roi_pct") is not None else ""
        return f"{data['count']} записей · {counts}{roi}"

    overview = "".join(f"<li><strong>{GROUPS[k]}</strong> · {count_line(v)}</li>" for k, v in report["groups"].items())
    diagnostics = "".join(
        f"<li><strong>{label}</strong> · {count_line(report['paper_diagnostics'][key])}</li>"
        for key, label in (("reference_ev_negative", "EV по независимой линии ниже нуля"),
                           ("reference_ev_nonnegative", "EV по независимой линии от нуля"),
                           ("over", "Тотал больше"), ("under", "Тотал меньше"))
    )
    markets = []
    for market, stats in sorted(report["published_markets"].items()):
        cal = stats["paired_calibration"]
        comparison = (
            f" · {cal['decisive_count']} исходов: модель {pct(cal['model_mean'], 100)}, "
            f"рынок {pct(cal['market_mean'], 100)}, победы {pct(cal['win_rate'], 100)}. "
            f"Brier модели {cal['model_brier']:.3f}, рынка {cal['market_brier']:.3f}."
            if cal["decisive_count"] else ""
        )
        markets.append(f"<li><strong>{format_value(market)}</strong> · {count_line(stats)}{comparison}</li>")
    cards = []
    for case in report["cases"]:
        group, before, decision, after = (case[k] for k in ("group", "before", "decision", "after"))
        status = after.get("status") or ""
        score = " : ".join(map(str, after["score"])) if after.get("score") else (
            f"голов {after['total']}" if "total" in after else "счёт отсутствует")
        reason = decision.get("reason")
        reason_labels = {
            "selected": "Модель выбрала вариант с наибольшим EV среди допущенных. Вероятность по другим букмекерам прошла порог 50%.",
            "market_against_pick": "Линия других букмекеров дала вероятность ниже 50%.",
        }
        explanation = reason_labels.get(reason, reason) if isinstance(reason, str) else " · ".join(reason or [])
        gate = decision.get("forward_price_gate")
        gate_labels = {
            "selected": "Пройден тест цены входа", "nonpositive_reference_ev": "EV по независимой цене ≤ 0",
            "missing_independent_quote": "Нет свежей независимой пары", "entry_quote_expired": "Цена входа устарела",
            "missing_push_probability": "Нет оценки вероятности возврата",
        }
        gate_note = (
            f"Проверка цены входа · {gate_labels.get(gate['reason'], gate['reason'])}."
            if gate else ""
        )
        reference_ev = decision.get("reference_ev")
        diagnosis = (
            "На цене входа независимая оценка давала отрицательное ожидание."
            if status == "lost" and reference_ev is not None and reference_ev < 0 else ""
        )
        rates = before.get("rates") or {}
        lead = (
            f"Модель ожидала {rates['opponent']:.2f} гола. "
            if isinstance(rates.get("opponent"), (int, float)) else ""
        )
        if group in {"published", "shadow"} and not before.get("selection_price_chronology_verified"):
            diagnosis = "В архиве отсутствует подтверждение времени получения выбранной котировки."
        side = {"over": "Больше", "under": "Меньше"}.get(decision["side"], decision["side"])
        archived = "".join(
            f"<h3>{label}</h3><pre>{escape(json.dumps(data, ensure_ascii=False, indent=2))}</pre>"
            for label, data in (("Вход перед матчем", before), ("Выход модели", decision), ("После матча", after))
        )
        cards.append(f"""<details class="case" data-group="{group}" data-status="{format_value(status)}">
<summary>{format_value(case["home"])} — {format_value(case["away"])} · {format_value(case["kickoff"])}
<br><small>{GROUPS[group]} · {format_value(side)} {format_value(decision["point"])} @ {format_value(decision["odds"])}
· {OUTCOMES.get(status, format_value(status))} · {format_value(score)}</small></summary>
<p>{format_value(explanation)} {lead}Вероятность модели {pct(decision.get("adjusted_probability") or decision.get("model_probability"), 100)}.
Рыночная оценка {pct(decision.get("reference_probability", decision.get("market_probability")), 100)}.
Безубыточный порог {pct(decision.get("break_even"), 100)}.
EV по независимой линии {pct(reference_ev, 100)}. {diagnosis} {format_value(gate_note)}</p>{archived}</details>""")

    options = "".join(f'<option value="{key}">{label}</option>' for key, label in GROUPS.items())
    template = """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>HARIZON — аудит прогнозов</title><style>
body{max-width:1050px;margin:2rem auto;padding:0 1rem;font:16px/1.55 system-ui;color:#172135;background:#f5f7fb}
summary{cursor:pointer;font-weight:650} details{border:1px solid #d5deeb;background:white;padding:.8rem;margin:.5rem 0;border-radius:8px}
small{font-weight:500;color:#446079} pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#eef3f8;padding:.8rem}
input,select{font:inherit;padding:.45rem;margin:.25rem;border:1px solid #8295a9;border-radius:5px}label{display:inline-block}
</style><main><h1>HARIZON — аудит прогнозов</h1><p>Срез на {date}. Время записей указано в UTC.</p>
<h2>Результаты по типу записи</h2><ul>{overview}</ul>
<h2>Публикации по рынкам</h2><ul>{markets}</ul>
<h2>Диагностика тестового фильтра</h2><ul>{diagnostics}</ul>
<p>EV по независимой линии учитывает цену входа и рыночную вероятность. Для целых тоталов учтена архивная вероятность возврата.
Итог одного матча показывает ошибку прогноза по исходу. Исторические группы помогают проверить гипотезы о систематической ошибке.</p>
<h2>Матчи</h2><label>Тип <select id="group"><option value="">Все</option>{options}</select></label>
<label>Итог <select id="outcome"><option value="">Все</option><option value="lost">Поражения</option>
<option value="won">Победы</option><option value="push">Возвраты</option></select></label>
<label>Команда <input id="query" type="search"></label><p id="count" aria-live="polite"></p>{cards}</main>
<script>
const group=document.querySelector('#group'),outcome=document.querySelector('#outcome'),query=document.querySelector('#query');
const cases=Array.from(document.querySelectorAll('.case'));
function filter(){let count=0; const term=query.value.trim().toLowerCase();
for(const row of cases){row.hidden=!!((group.value && row.dataset.group!==group.value) ||
(outcome.value && row.dataset.status!==outcome.value) || !row.querySelector('summary').textContent.toLowerCase().includes(term));
if(!row.hidden) count++}
document.querySelector('#count').textContent='Показано '+count+' из '+cases.length;}
for(const input of [group,outcome,query])input.addEventListener('input',filter);
filter();
</script></html>"""
    for key, value in (("date", format_value(report["created_at"])), ("overview", overview), ("diagnostics", diagnostics),
                       ("markets", "".join(markets)), ("options", options), ("cards", "".join(cards))):
        template = template.replace("{" + key + "}", value)
    return template


def export(history, state, closing, now, path=REPORT):
    report = audit(history, state, closing, now)
    path = Path(path)
    write_json(path, report)
    html = path.with_suffix(".html")
    temporary = html.with_suffix(".tmp")
    temporary.write_text(render(report), encoding="utf-8")
    temporary.replace(html)
    return {"groups": report["groups"], "paper_diagnostics": report["paper_diagnostics"],
            "html": str(html), "json": str(path)}
