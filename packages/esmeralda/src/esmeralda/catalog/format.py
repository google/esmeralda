# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Human-readable formatters for ``esmeralda catalog show`` (``dashboard``, ``table``, and ``tree``)."""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from typing import Any

MAX_WIDTH = 120
_CALLER_HEADERS = ("caller", "identity", "via", "pays (team / cost centers)", "extras")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_DASHBOARD_MAX_TEAMS = 8
_DASHBOARD_INLINE_BILLING_MAX_TEAMS = 6
_UNMAPPED_TEAM = "(unmapped)"
_FINDING_ORDER = (
    ("not-enforced", "grant declared but not enforced", "grants declared but not enforced"),
    ("unused", "target with no callers", "targets with no callers"),
    ("wide-open", "target above wide-open threshold", "targets above wide-open threshold"),
    ("unattributed", "caller with no team / cost center mapping", "callers with no team / cost center mapping"),
    ("route-mismatch", "route mismatch (gateway != ingress)", "route mismatches (gateway != ingress)"),
    ("example", "example or not-compiled entry", "example or not-compiled entries"),
)


def _display_width(text: str) -> int:
    """Estimate terminal display width, counting ANSI codes as 0 and wide/emoji chars as 2."""
    plain = _ANSI_RE.sub("", text)
    width = 0
    i = 0
    length = len(plain)
    while i < length:
        ch = plain[i]
        if (
            ch in ("\ufe0e", "\ufe0f", "\u200d")
            or unicodedata.combining(ch)
            or unicodedata.category(ch) in ("Mn", "Me", "Cf")
        ):
            i += 1
            continue
        if i + 1 < length and plain[i + 1] == "\ufe0f":
            # Emoji presentation selector (VS16) promotes the preceding symbol to 2 columns.
            width += 2
            i += 2
            continue
        if i + 1 < length and plain[i + 1] == "\ufe0e":
            # Text presentation selector (VS15) keeps the preceding symbol at 1 column.
            width += 1
            i += 2
            continue
        if unicodedata.east_asian_width(ch) in ("W", "F") or ord(ch) >= 0x1F000:
            width += 2
        else:
            width += 1
        i += 1
    return width


def use_color(color: bool | None = None) -> bool:
    """Whether ANSI color codes should be emitted (respecting ``NO_COLOR`` and non-TTY stdout)."""
    if color is not None:
        return color
    if os.environ.get("NO_COLOR"):
        return False
    return bool(hasattr(sys.stdout, "isatty") and sys.stdout.isatty())


def _paint(text: str, code: str, *, color: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if color and text else text


def _pad(plain: str, width: int, styled: str | None = None) -> str:
    rendered = styled if styled is not None else plain
    gap = max(0, width - len(plain))
    return rendered + (" " * gap)


def _short_registry_note(registry: str) -> str:
    if registry.startswith("Google API entry"):
        return "Google API entry (agents opt in via google_apis)"
    if "adopted:" in registry:
        group = registry.split(" (", 1)[0]
        return f"{group} (adopted engine URLs, per-target)"
    if registry.endswith(" (per-target caller list)"):
        group = registry[: -len(" (per-target caller list)")]
        return f"{group} (per-target)"
    return registry


def _format_extra_value(key: str, value: Any) -> str:
    if isinstance(value, list):
        return ",".join(str(item) for item in value)
    if isinstance(value, dict):
        if key == "quota":
            parts = []
            for k, v in value.items():
                if k == "tokens_per_minute":
                    parts.append(f"{v}tpm")
                elif k == "requests_per_minute":
                    parts.append(f"{v}rpm")
                else:
                    parts.append(f"{k}={v}")
            return ",".join(parts)
        return ",".join(f"{k}={v}" for k, v in value.items())
    return str(value)


def _route_segment(target: dict[str, Any], *, color: bool) -> tuple[str, str, bool]:
    gateway = target.get("gateway") or "-"
    ingress = target.get("ingress_backend")
    if ingress is not None and ingress != gateway:
        plain = f"⚠️ route: gateway={gateway} != ingress={ingress}"
        return plain, _paint(plain, "33;1", color=color), True
    plain = f"route: {gateway}"
    styled = _paint("route: ", "2", color=color) + gateway
    return plain, styled, False


def _badge_segments(target: dict[str, Any], *, color: bool) -> list[tuple[str, str]]:
    badges: list[tuple[str, str]] = []
    if target.get("example"):
        badges.append(("[example]", _paint("[example]", "36", color=color)))
    if not target.get("compiled") and not target.get("registry"):
        badges.append(("[not compiled]", _paint("[not compiled]", "33", color=color)))
    if target.get("adopted_from"):
        text = f"[adopted from {target['adopted_from']}]"
        badges.append((text, _paint(text, "36", color=color)))
    return badges


def _target_header(target: dict[str, Any], *, color: bool) -> str:
    name = _paint(target["target"], "1", color=color)
    sep = _paint(" · ", "2", color=color)
    kind = _paint(target["kind"], "36", color=color)
    owner = _paint("owner ", "2", color=color) + target["owner_team"]
    return f"🎯 {name}{sep}{kind}{sep}{owner}"


def _detail_segments(target: dict[str, Any], *, color: bool) -> tuple[list[tuple[str, str]], bool]:
    segments: list[tuple[str, str]] = []
    if target.get("deploy"):
        dep = str(target["deploy"])
        segments.append((dep, dep))
    route_plain, route_styled, mismatch = _route_segment(target, color=color)
    segments.append((route_plain, route_styled))
    if target.get("registry") and not target.get("compiled"):
        note = _short_registry_note(str(target["registry"]))
        segments.append((f"registry: {note}", _paint("registry: ", "2", color=color) + note))
    badges = _badge_segments(target, color=color)
    if badges:
        segments.append((" ".join(p for p, _ in badges), " ".join(s for _, s in badges)))
    return segments, mismatch


def _pack_segments(
    segments: list[tuple[str, str]],
    indent: str,
    *,
    color: bool,
    max_width: int = MAX_WIDTH,
) -> list[str]:
    if not segments:
        return []
    plain_sep = " · "
    styled_sep = _paint(plain_sep, "2", color=color)
    lines: list[str] = []
    cur_plain = ""
    cur_styled = ""
    for plain, styled in segments:
        if not cur_plain:
            cur_plain = indent + plain
            cur_styled = indent + styled
        elif len(cur_plain) + len(plain_sep) + len(plain) <= max_width:
            cur_plain += plain_sep + plain
            cur_styled += styled_sep + styled
        else:
            lines.append(cur_styled)
            cur_plain = indent + plain
            cur_styled = indent + styled
    if cur_plain:
        lines.append(cur_styled)
    return lines


def format_provenance(prov: dict[str, Any], *, indent: str = "   ", color: bool = False) -> list[str]:
    """Render target or team provenance lines."""
    lines: list[str] = []
    entry = prov.get("entry") or {}
    if entry:
        text = f"{indent}↳ from {entry.get('source')} ({entry.get('origin')})"
        lines.append(_paint(text, "2", color=color))
    for path, record in (prov.get("fields") or {}).items():
        shadowed = record.get("shadowed") or []
        losers = f"; shadows {', '.join(s['source'] for s in shadowed)}" if shadowed else ""
        where = f"{record.get('origin')}, {record.get('strategy', '-')}{losers}"
        text = f"{indent}  {path}: {record.get('source')} ({where})"
        lines.append(_paint(text, "2", color=color))
    return lines


def _caller_extras(caller: dict[str, Any], *, color: bool) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for key in ("product", "tools", "quota"):
        if caller.get(key):
            val = _format_extra_value(key, caller[key])
            tok = f"{key}={val}"
            items.append((tok, tok))
    if caller.get("enforced"):
        items.append(("[enforced]", _paint("[enforced]", "32", color=color)))
    else:
        items.append(("[declared only]", _paint("[declared only]", "33", color=color)))
    return items


def _split_long_token(plain: str, styled: str, budget: int) -> list[tuple[str, str]]:
    if len(plain) <= budget or "," not in plain or plain != styled:
        return [(plain, styled)]
    out: list[tuple[str, str]] = []
    cur = ""
    parts = plain.split(",")
    for idx, part in enumerate(parts):
        piece = part if idx == len(parts) - 1 else f"{part},"
        if not cur or len(cur) + len(piece) <= budget:
            cur += piece
        else:
            out.append((cur, cur))
            cur = piece
    if cur:
        out.append((cur, cur))
    return out


def _wrap_tokens(tokens: list[tuple[str, str]], budget: int) -> list[tuple[str, str]]:
    expanded = [piece for p, s in tokens for piece in _split_long_token(p, s, budget)]
    lines: list[tuple[str, str]] = []
    cur_p = ""
    cur_s = ""
    for plain, styled in expanded:
        if not cur_p:
            cur_p, cur_s = plain, styled
        elif len(cur_p) + 1 + len(plain) <= budget:
            cur_p += " " + plain
            cur_s += " " + styled
        else:
            lines.append((cur_p, cur_s))
            cur_p, cur_s = plain, styled
    if cur_p:
        lines.append((cur_p, cur_s))
    return lines or [("", "")]


def _wrap_pays(team: str, cost_centers: list[str], budget: int) -> list[str]:
    if not cost_centers:
        return [team]
    joined = ", ".join(cost_centers)
    single = f"{team} / {joined}"
    if len(single) <= budget:
        return [single]
    if len(f"/ {joined}") <= budget:
        return [team, f"/ {joined}"]
    out = [team]
    cur = "/ "
    for idx, cc in enumerate(cost_centers):
        piece = cc if idx == len(cost_centers) - 1 else f"{cc},"
        sep = "" if cur == "/ " else " "
        if cur == "/ " or len(cur) + len(sep) + len(piece) <= budget:
            cur += sep + piece
        else:
            out.append(cur)
            cur = piece
    if cur.strip():
        out.append(cur)
    return out


def _format_callers_table(callers: list[dict[str, Any]], *, color: bool) -> list[str]:
    if not callers:
        return [_paint("   (no callers)", "2", color=color)]

    indent = "   "
    gap = "  "
    rows_single: list[dict[str, Any]] = []
    for c in callers:
        pays = c.get("pays") or {}
        team = pays.get("team") or "-"
        ccs = list(pays.get("cost_centers") or [])
        pays_text = f"{team} / {', '.join(ccs)}" if ccs else team
        extras = _caller_extras(c, color=color)
        extras_plain = " ".join(p for p, _ in extras)
        extras_styled = " ".join(s for _, s in extras)
        rows_single.append({
            "caller": c["caller"],
            "identity": c["identity"],
            "via": c.get("gateway") or "-",
            "team": team,
            "ccs": ccs,
            "pays_text": pays_text,
            "extras": extras,
            "extras_plain": extras_plain,
            "extras_styled": extras_styled,
        })

    w_caller = max(len(_CALLER_HEADERS[0]), *(len(r["caller"]) for r in rows_single))
    w_ident = max(len(_CALLER_HEADERS[1]), *(len(r["identity"]) for r in rows_single))
    w_via = max(len(_CALLER_HEADERS[2]), *(len(r["via"]) for r in rows_single))
    w_pays = max(len(_CALLER_HEADERS[3]), *(len(r["pays_text"]) for r in rows_single))
    w_extras = max(len(_CALLER_HEADERS[4]), *(len(r["extras_plain"]) for r in rows_single))

    fixed_overhead = len(indent) + 4 * len(gap)
    wrap_mode = (fixed_overhead + w_caller + w_ident + w_via + w_pays + w_extras) > MAX_WIDTH

    rendered_rows: list[tuple[str, str, str, list[str], list[tuple[str, str]]]] = []
    if not wrap_mode:
        for r in rows_single:
            rendered_rows.append(
                (r["caller"], r["identity"], r["via"], [r["pays_text"]], [(r["extras_plain"], r["extras_styled"])])
            )
    else:
        max_team_or_cc = max(
            len(_CALLER_HEADERS[3]),
            *(max(len(r["team"]), len(f"/ {', '.join(r['ccs'])}") if r["ccs"] else 0) for r in rows_single),
        )
        pays_room = max(len(_CALLER_HEADERS[3]), MAX_WIDTH - fixed_overhead - w_caller - w_ident - w_via - 18)
        pays_budget = min(max_team_or_cc, pays_room)
        wrapped_pays = [_wrap_pays(r["team"], r["ccs"], pays_budget) for r in rows_single]
        w_pays = max(len(_CALLER_HEADERS[3]), *(len(line) for lines in wrapped_pays for line in lines))
        extras_budget = max(16, MAX_WIDTH - (fixed_overhead + w_caller + w_ident + w_via + w_pays))
        for r, p_lines in zip(rows_single, wrapped_pays, strict=True):
            e_lines = _wrap_tokens(r["extras"], extras_budget)
            rendered_rows.append((r["caller"], r["identity"], r["via"], p_lines, e_lines))

    header_plain = (
        f"{indent}"
        f"{_pad(_CALLER_HEADERS[0], w_caller)}{gap}"
        f"{_pad(_CALLER_HEADERS[1], w_ident)}{gap}"
        f"{_pad(_CALLER_HEADERS[2], w_via)}{gap}"
        f"{_pad(_CALLER_HEADERS[3], w_pays)}{gap}"
        f"{_CALLER_HEADERS[4]}"
    )
    out = [_paint(header_plain, "2", color=color)]
    for caller, ident, via, p_lines, e_lines in rendered_rows:
        n_sub = max(len(p_lines), len(e_lines))
        for idx in range(n_sub):
            c_col = _pad(caller if idx == 0 else "", w_caller)
            i_col = _pad(ident if idx == 0 else "", w_ident)
            v_col = _pad(via if idx == 0 else "", w_via)
            p_text = p_lines[idx] if idx < len(p_lines) else ""
            e_plain, e_styled = e_lines[idx] if idx < len(e_lines) else ("", "")
            p_col = _pad(p_text, w_pays) if e_plain else p_text
            line = f"{indent}{c_col}{gap}{i_col}{gap}{v_col}{gap}{p_col}"
            if e_plain:
                line += f"{gap}{e_styled}"
            out.append(line.rstrip())
    return out


def _format_target_tree(
    target: dict[str, Any],
    *,
    is_last: bool,
    color: bool,
) -> tuple[list[str], bool]:
    branch = "└─ " if is_last else "├─ "
    cont = "   " if is_last else "│  "
    lines = [f"{branch}{_target_header(target, color=color)}"]
    segments, mismatch = _detail_segments(target, color=color)
    callers = target.get("callers") or []

    detail_lines = _pack_segments(segments, "", color=color, max_width=MAX_WIDTH - len(cont) - 3)
    for idx, dline in enumerate(detail_lines):
        prefix = f"{cont}├─ " if idx == 0 else f"{cont}│  "
        lines.append(f"{prefix}{dline}")

    if target.get("provenance"):
        lines += format_provenance(target["provenance"], indent=f"{cont}│  ", color=color)

    if not callers:
        lines.append(f"{cont}└─ {_paint('(no callers)', '2', color=color)}")
        return lines, mismatch

    for idx, c in enumerate(callers):
        c_last = idx == len(callers) - 1
        c_branch = f"{cont}└─ " if c_last else f"{cont}├─ "
        c_cont = f"{cont}   " if c_last else f"{cont}│  "
        pays = c.get("pays") or {}
        team = pays.get("team") or "-"
        ccs = ", ".join(pays.get("cost_centers") or [])
        pays_text = f"{team} / {ccs}" if ccs else team
        via_text = c.get("gateway") or "-"
        extras = _caller_extras(c, color=color)
        parts: list[tuple[str, str]] = [
            (c["caller"], _paint(c["caller"], "1", color=color)),
            (c["identity"], c["identity"]),
            (f"via {via_text}", f"via {via_text}"),
            (f"pays: {pays_text}", f"pays: {pays_text}"),
            *extras,
        ]
        plain_sep = " · "
        styled_sep = _paint(plain_sep, "2", color=color)
        cur_p = c_branch
        cur_s = c_branch
        first_on_line = True
        for plain, styled in parts:
            joiner_p = "" if first_on_line else plain_sep
            joiner_s = "" if first_on_line else styled_sep
            if first_on_line or len(cur_p) + len(joiner_p) + len(plain) <= MAX_WIDTH:
                cur_p += joiner_p + plain
                cur_s += joiner_s + styled
                first_on_line = False
            else:
                lines.append(cur_s)
                cur_p = c_cont + plain
                cur_s = c_cont + styled
                first_on_line = False
        if cur_p:
            lines.append(cur_s)
    return lines, mismatch


def _format_teams(teams: list[dict[str, Any]], *, color: bool) -> list[str]:
    lines: list[str] = []
    for team in teams:
        projects = f" projects={', '.join(team['projects'])}" if team.get("projects") else ""
        cc = ", ".join(team.get("cost_centers") or []) or "-"
        lines.append(f"👥 {_paint(team['team'], '1', color=color)} (cost centres {cc}){projects}")
        if team.get("provenance"):
            lines += format_provenance(team["provenance"], color=color)
    return lines


def _format_summary(targets: list[dict[str, Any]], mismatches: int, *, color: bool) -> str:
    n_targets = len(targets)
    n_grants = sum(len(t.get("callers") or []) for t in targets)
    n_examples = sum(1 for t in targets if t.get("example"))
    parts = [
        f"{n_targets} target{'s' if n_targets != 1 else ''}",
        f"{n_grants} grant{'s' if n_grants != 1 else ''}",
    ]
    if n_examples:
        parts.append(f"{n_examples} example{'s' if n_examples != 1 else ''}")
    if mismatches:
        mismatch_text = f"⚠️ {mismatches} route mismatch{'es' if mismatches != 1 else ''}"
        parts.append(_paint(mismatch_text, "33;1", color=color))
    sep = _paint(" · ", "2", color=color)
    label = _paint("Summary: ", "1", color=color)
    return label + sep.join(parts)


def _format_legend(*, color: bool) -> list[str]:
    def entry(key: str, text: str) -> str:
        return f"  {_paint(f'{key:<13}', '2', color=color)} {text}"

    cont = " " * 16
    return [
        _paint("Legend:", "1", color=color),
        entry("route / via", "direct = entry point directly to Cloud Run / Agent Runtime; apigee = Apigee gateway;"),
        f"{cont}agent_gateway = outbound Central Agent Gateway (mismatch shows gateway != ingress)",
        entry("identity", "workload (agent) = agent's own Agent Identity; non-agent: service_account, group,"),
        f"{cont}apigee_app, federated (OIDC), spiffe",
        entry("pays", "calling team / cost centers this caller may declare"),
        entry("policy", "unmapped_caller=deny|flag (guard action on unknown caller);"),
        f"{cont}declared_mismatch=reject|bill_own_team (foreign cost center handling)",
        entry(
            "badges",
            f"{_paint('[enforced]', '32', color=color)} compiled into IAM/gateway; "
            f"{_paint('[declared only]', '33', color=color)} not enforced;",
        ),
        f"{cont}{_paint('[example]', '36', color=color)} {_paint('[not compiled]', '33', color=color)} "
        f"skipped from enforcement; {_paint('[adopted from <src>]', '36', color=color)} pinned entry",
    ]


def format_show(
    data: dict[str, Any],
    *,
    fmt: str = "table",
    legend: bool = True,
    color: bool | None = None,
    limit: int | None = None,
    show_all: bool = False,
) -> str:
    """Format the output of :func:`esmeralda.catalog.show` for humans."""
    if fmt not in ("table", "tree"):
        raise ValueError(f"unsupported catalog show format: {fmt!r}")
    if limit is not None and limit < 0:
        raise ValueError(f"limit must be non-negative, got {limit}")
    use_ansi = use_color(color)
    policy = data.get("policy") or {}
    env_label = f"Catalog {data.get('env')!r}"
    header = (
        f"📇 {_paint(env_label, '1', color=use_ansi)}"
        f"{_paint(' · ', '2', color=use_ansi)}"
        f"{_paint('policy:', '2', color=use_ansi)} "
        f"unmapped_caller={policy.get('unmapped_caller', '-')}, "
        f"declared_mismatch={policy.get('declared_mismatch', '-')}"
    )
    lines: list[str] = [header]
    all_targets = data.get("targets") or []
    truncated = 0
    if limit is not None and not show_all and len(all_targets) > limit:
        targets = all_targets[:limit]
        truncated = len(all_targets) - limit
    else:
        targets = all_targets
    mismatches = 0

    if not all_targets:
        lines.append("")
        lines.append(_paint("   (no matching targets)", "2", color=use_ansi))
    elif fmt == "tree":
        for idx, t in enumerate(targets):
            lines.append("")
            block, _ = _format_target_tree(t, is_last=idx == len(targets) - 1, color=use_ansi)
            lines += block
    else:
        for t in targets:
            lines.append("")
            lines.append(_target_header(t, color=use_ansi))
            segments, _ = _detail_segments(t, color=use_ansi)
            lines += _pack_segments(segments, "   ", color=use_ansi)
            if t.get("provenance"):
                lines += format_provenance(t["provenance"], color=use_ansi)
            lines += _format_callers_table(t.get("callers") or [], color=use_ansi)

    # Count route mismatches across ALL matching targets so the Summary line stays
    # accurate even when the rendered list is truncated by --limit.
    mismatches = sum(
        1
        for t in all_targets
        if t.get("ingress_backend") is not None and t.get("ingress_backend") != t.get("gateway")
    )

    if truncated:
        lines.append("")
        lines.append(
            _paint(
                f"… and {truncated} more · narrow with --target <name> or --caller <name> · or use --all",
                "2",
                color=use_ansi,
            )
        )

    if data.get("teams"):
        lines.append("")
        lines += _format_teams(data["teams"], color=use_ansi)

    lines.append("")
    lines.append(_format_summary(all_targets, mismatches, color=use_ansi))
    if legend:
        lines.append("")
        lines += _format_legend(color=use_ansi)
    return "\n".join(lines)


def _format_num(value: int) -> str:
    return f"{value:,}"


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{_format_num(count)} {word}"


def _format_team_matrix(
    caller_owner: dict[tuple[str, str], int],
    *,
    color: bool,
) -> list[str]:
    caller_out: Counter[str] = Counter()
    owner_in: Counter[str] = Counter()
    for (ct, ot), count in caller_owner.items():
        if count <= 0:
            continue
        caller_out[ct] += count
        owner_in[ot] += count
    if not caller_out:
        return [_paint("Who calls whom: (no grants)", "2", color=color)]

    # Rows are caller teams (outbound > 0, sorted by outbound desc, name asc).
    # Columns are owner teams (inbound > 0, sorted by inbound desc, name asc).
    # Synthetic "(unmapped)" is kept separate so it never inflates real team or "other (N)" counts.
    real_callers = sorted(
        ((t, c) for t, c in caller_out.items() if t != _UNMAPPED_TEAM and c > 0),
        key=lambda item: (-item[1], item[0]),
    )
    has_unmapped_row = caller_out.get(_UNMAPPED_TEAM, 0) > 0
    real_owners = sorted(
        ((t, c) for t, c in owner_in.items() if t != _UNMAPPED_TEAM and c > 0),
        key=lambda item: (-item[1], item[0]),
    )
    has_unmapped_col = owner_in.get(_UNMAPPED_TEAM, 0) > 0

    top_callers = [name for name, _ in real_callers[:_DASHBOARD_MAX_TEAMS]]
    other_callers_count = len(real_callers) - len(top_callers)
    other_row_label = f"other ({other_callers_count})" if other_callers_count > 0 else None
    row_labels = list(top_callers)
    if other_row_label is not None:
        row_labels.append(other_row_label)
    if has_unmapped_row:
        row_labels.append(_UNMAPPED_TEAM)

    top_owners = [name for name, _ in real_owners[:_DASHBOARD_MAX_TEAMS]]
    other_owners_count = len(real_owners) - len(top_owners)
    other_col_label = f"other ({other_owners_count})" if other_owners_count > 0 else None
    col_labels = list(top_owners)
    if other_col_label is not None:
        col_labels.append(other_col_label)
    if has_unmapped_col:
        col_labels.append(_UNMAPPED_TEAM)

    row_bucket = {name: name for name in top_callers}
    if has_unmapped_row:
        row_bucket[_UNMAPPED_TEAM] = _UNMAPPED_TEAM
    col_bucket = {name: name for name in top_owners}
    if has_unmapped_col:
        col_bucket[_UNMAPPED_TEAM] = _UNMAPPED_TEAM

    matrix: dict[tuple[str, str], int] = defaultdict(int)
    row_totals: Counter[str] = Counter()
    for (ct, ot), count in caller_owner.items():
        if count <= 0:
            continue
        rb = row_bucket.get(ct, other_row_label or ct)
        cb = col_bucket.get(ot, other_col_label or ot)
        matrix[(rb, cb)] += count
        row_totals[rb] += count

    # Size columns so the entire matrix always fits within MAX_WIDTH.
    indent = "   "
    gap = "  "
    row_header = "caller \\ owner"
    row_w = max(len(row_header), *(len(lbl) for lbl in row_labels))
    total_w = max(len("total"), *(len(_format_num(row_totals[lbl])) for lbl in row_labels))

    # Reserve space for indent, row label, gaps, and total column.
    n_cols = len(col_labels)
    max_col_total = MAX_WIDTH - len(indent) - row_w - total_w - (n_cols + 1) * len(gap)
    min_cell_w = max(
        3,
        max(
            (len(_format_num(matrix[(r, c)])) for r in row_labels for c in col_labels),
            default=3,
        ),
    )
    cap = max(min_cell_w, max_col_total // max(1, n_cols)) if max_col_total > 0 else min_cell_w
    # If labels still exceed available width, trim row_w first down to a sensible floor.
    if max_col_total < n_cols * min_cell_w:
        row_w = max(12, min(row_w, MAX_WIDTH - len(indent) - total_w - (n_cols + 1) * len(gap) - n_cols * min_cell_w))
        max_col_total = MAX_WIDTH - len(indent) - row_w - total_w - (n_cols + 1) * len(gap)
        cap = max(min_cell_w, max_col_total // max(1, n_cols))

    col_headers = [_clip(lbl, cap) for lbl in col_labels]
    col_widths = [
        max(
            len(col_headers[i]),
            *(len(_format_num(matrix[(r, col_labels[i])])) if matrix[(r, col_labels[i])] else 1 for r in row_labels),
        )
        for i in range(n_cols)
    ]

    if other_callers_count > 0 and other_owners_count > 0:
        title_suffix = f", top {_DASHBOARD_MAX_TEAMS} teams"
    elif other_callers_count > 0:
        title_suffix = f", top {_DASHBOARD_MAX_TEAMS} callers"
    elif other_owners_count > 0:
        title_suffix = f", top {_DASHBOARD_MAX_TEAMS} owners"
    else:
        title_suffix = ""
    lines = [_paint(f"Who calls whom (grants, caller team → owner team{title_suffix})", "1", color=color)]
    hdr = (
        indent
        + _pad(_clip(row_header, row_w), row_w)
        + gap
        + gap.join(col_headers[i].rjust(col_widths[i]) for i in range(n_cols))
        + gap
        + "total".rjust(total_w)
    )
    lines.append(_paint(hdr, "2", color=color))

    for r_lbl in row_labels:
        row_cells = []
        for i, c_lbl in enumerate(col_labels):
            val = matrix[(r_lbl, c_lbl)]
            cell = _format_num(val) if val else "—"
            row_cells.append(cell.rjust(col_widths[i]))
        line = (
            indent
            + _pad(_clip(r_lbl, row_w), row_w)
            + gap
            + gap.join(row_cells)
            + gap
            + _format_num(row_totals[r_lbl]).rjust(total_w)
        )
        lines.append(line)
    return lines


def format_dashboard(
    data: dict[str, Any],
    *,
    findings_list: list[dict[str, Any]],
    teams: dict[str, Any] | None = None,
    targets_raw: dict[str, Any] | None = None,
    wide_open_threshold: int = 50,
    color: bool | None = None,
) -> str:
    """Format the bounded overview dashboard for ``esmeralda catalog show``."""
    use_ansi = use_color(color)
    policy = data.get("policy") or {}
    targets = data.get("targets") or []
    env = data.get("env") or "-"

    n_agents = 0
    n_mcps = 0
    n_tools = 0
    n_models = 0
    n_http = 0
    n_grants = 0
    n_enforced = 0
    routes: Counter[str] = Counter()
    caller_owner: dict[tuple[str, str], int] = defaultdict(int)
    team_out: Counter[str] = Counter()
    team_ccs: dict[str, set[str]] = defaultdict(set)
    all_teams: set[str] = set()

    for t in targets:
        kind = t.get("kind") or ""
        owner_team = t.get("owner_team") or ""
        if owner_team and owner_team != _UNMAPPED_TEAM:
            all_teams.add(owner_team)
        if kind in ("a2a", "adk"):
            n_agents += 1
        elif kind == "mcp":
            n_mcps += 1
            raw = (targets_raw or {}).get(t.get("target") or "") or {}
            n_tools += len(t.get("tools") or raw.get("tools") or [])
        elif kind == "model":
            n_models += 1
        elif kind == "http":
            n_http += 1
        for c in t.get("callers") or []:
            n_grants += 1
            if c.get("enforced"):
                n_enforced += 1
            route = c.get("gateway") or t.get("gateway") or "direct"
            routes[route] += 1
            pays = c.get("pays") or {}
            raw_ct = pays.get("team")
            ct = raw_ct if raw_ct else _UNMAPPED_TEAM
            if raw_ct and raw_ct != _UNMAPPED_TEAM:
                all_teams.add(raw_ct)
                for cc in pays.get("cost_centers") or []:
                    team_ccs[raw_ct].add(str(cc))
                team_out[raw_ct] += 1
            caller_owner[(ct, owner_team or "-")] += 1

    # Also include teams defined in the catalog with no grants yet.
    for t_name, t_info in (teams or {}).items():
        if t_name and t_name != _UNMAPPED_TEAM:
            all_teams.add(t_name)
            for cc in (t_info or {}).get("cost_centers") or []:
                team_ccs[t_name].add(str(cc))
    for t_row in data.get("teams") or []:
        t_name = t_row.get("team")
        if t_name and t_name != _UNMAPPED_TEAM:
            all_teams.add(t_name)
            for cc in t_row.get("cost_centers") or []:
                team_ccs[t_name].add(str(cc))

    env_label = f"Catalog {env!r}"
    header_1 = (
        f"📇 {_paint(env_label, '1', color=use_ansi)}"
        f"{_paint(' · ', '2', color=use_ansi)}"
        f"{_paint('policy:', '2', color=use_ansi)} "
        f"unmapped_caller={policy.get('unmapped_caller', '-')}, "
        f"declared_mismatch={policy.get('declared_mismatch', '-')}"
    )
    mcp_part = f"{_plural(n_mcps, 'MCP server')}"
    if n_tools:
        mcp_part += f" ({_plural(n_tools, 'tool')})"
    summary_parts = [
        _plural(n_agents, "agent"),
        mcp_part,
        _plural(n_models, "model"),
        f"{_format_num(n_http)} http",
        _plural(len(all_teams), "team"),
        _plural(n_grants, "grant"),
    ]
    header_2 = "   " + " · ".join(summary_parts)

    lines: list[str] = [header_1, header_2, ""]
    lines += _format_team_matrix(caller_owner, color=use_ansi)
    lines.append("")

    # Routes (1 line)
    route_keys = ["direct", "apigee", "agent_gateway"]
    extra_routes = sorted(k for k in routes if k not in route_keys)
    route_parts = [f"{k} {_format_num(routes[k])}" for k in (*route_keys, *extra_routes)]
    route_line = f"{_paint('Routes', '1', color=use_ansi)}       " + " · ".join(route_parts)
    if _display_width(route_line) > MAX_WIDTH:
        route_line = f"{_paint('Routes', '1', color=use_ansi)}       " + _clip(" · ".join(route_parts), MAX_WIDTH - 13)
    lines.append(route_line)

    # Enforcement (1 line)
    n_declared = n_grants - n_enforced
    lines.append(
        f"{_paint('Enforcement', '1', color=use_ansi)}  "
        f"{_format_num(n_enforced)} enforced · {_format_num(n_declared)} declared only"
    )

    # Billing (<= 3 lines)
    all_ccs = {cc for ccs in team_ccs.values() for cc in ccs}
    if len(all_teams) <= _DASHBOARD_INLINE_BILLING_MAX_TEAMS:
        ordered_teams = sorted(all_teams)
        entries = []
        for t_name in ordered_teams:
            ccs = sorted(team_ccs.get(t_name) or ())
            entries.append(f"{t_name} → {', '.join(ccs) if ccs else '-'}")
        inline = " · ".join(entries)
        line = f"{_paint('Billing', '1', color=use_ansi)}      calling team pays: {inline}"
        if _display_width(line) <= MAX_WIDTH:
            lines.append(line)
        else:
            lines.append(
                f"{_paint('Billing', '1', color=use_ansi)}      "
                f"calling team pays · {_plural(len(all_teams), 'team')} · {_plural(len(all_ccs), 'cost center')}"
            )
            lines.append("             " + _clip(inline, MAX_WIDTH - 13))
    else:
        lines.append(
            f"{_paint('Billing', '1', color=use_ansi)}      "
            f"calling team pays · {_plural(len(all_teams), 'team')} · {_plural(len(all_ccs), 'cost center')}"
        )
        top_payers = sorted(team_out.items(), key=lambda item: (-item[1], item[0]))[:3]
        if top_payers:
            payer_text = " · ".join(f"{name} {_plural(cnt, 'grant')}" for name, cnt in top_payers)
            lines.append("             " + _clip(f"top payers: {payer_text}", MAX_WIDTH - 13))

    # Needs attention (<= 8 lines)
    lines.append("")
    finding_counts = Counter(f["kind"] for f in findings_list)
    active_findings = [(k, sing, plur) for k, sing, plur in _FINDING_ORDER if finding_counts[k] > 0]
    if not active_findings:
        lines.append(_paint("✅ Needs attention: none", "32", color=use_ansi))
    else:
        single_findings: dict[str, dict[str, Any]] = {}
        for f in findings_list:
            k = f["kind"]
            if finding_counts[k] == 1:
                single_findings[k] = f

        max_right_len = max(len("list them with"), *(len(f"--issues {k}") for k, _, _ in active_findings))
        max_label_w = MAX_WIDTH - max_right_len
        rows: list[tuple[str, str]] = []
        for kind, sing, plur in active_findings:
            count = finding_counts[kind]
            desc = (
                f"{_format_num(count)} target{'s' if count != 1 else ''} with more than {wide_open_threshold} callers"
                if kind == "wide-open"
                else f"{_format_num(count)} {sing if count == 1 else plur}"
            )
            if count == 1 and kind in single_findings:
                item = single_findings[kind]
                if kind == "unattributed":
                    name = item.get("caller") or item.get("target") or ""
                elif kind == "not-enforced":
                    name = f"{item['caller']} → {item['target']}" if item.get("caller") else item.get("target") or ""
                else:
                    name = item.get("target") or ""
                if name:
                    # Leave 3 chars indent, 3 chars for " ()", and 2 chars gap before --issues column.
                    room = max_label_w - 3 - _display_width(desc) - 5
                    if room > 4:
                        desc = f"{desc} ({_clip(str(name), room)})"
            rows.append((f"   {desc}", f"--issues {kind}"))

        label_w = min(
            max_label_w,
            max(56, *(_display_width(left) + 2 for left, _ in rows)),
        )
        hdr_left = "⚠️ Needs attention"
        lines.append(
            _paint(hdr_left, "33;1", color=use_ansi)
            + " " * max(2, label_w - _display_width(hdr_left))
            + _paint("list them with", "2", color=use_ansi)
        )
        for left, right in rows:
            pad_len = max(2, label_w - _display_width(left))
            lines.append(left + " " * pad_len + right)

    # Drill down (1 line)
    lines.append("")
    lines.append(
        _paint("Drill down: ", "2", color=use_ansi)
        + "--target <name> · --caller <name> · --format table|tree · --issues <kind>"
    )
    return "\n".join(lines)


def _clip(text: str, width: int) -> str:
    return text if len(text) <= width else text[: max(1, width - 1)] + "…"


def _format_findings_header(
    findings_list: list[dict[str, Any]],
    *,
    env: str,
    issue: str,
    target: str | None,
    caller: str | None,
) -> tuple[str, str]:
    count = len(findings_list)
    if issue == "all":
        noun = "finding" if count == 1 else "findings"
    elif issue == "unattributed":
        noun = "unattributed caller" if count == 1 else "unattributed callers"
    else:
        noun = f"{issue} finding" if count == 1 else f"{issue} findings"
    scope_parts = []
    if target:
        scope_parts.append(f"target={target}")
    if caller:
        scope_parts.append(f"caller={caller}")
    scope = f" ({', '.join(scope_parts)})" if scope_parts else ""
    if not findings_list:
        empty_noun = (
            "unattributed callers"
            if issue == "unattributed"
            else ("findings" if issue == "all" else f"{issue} findings")
        )
        plain = f"✅ No {empty_noun} in '{env}'{scope}."
        if len(plain) + 1 > MAX_WIDTH:
            plain = f"✅ No {empty_noun} in '{env}'."
        return plain, "32"
    plain = f"⚠️ {count} {noun} in '{env}'{scope}:"
    if len(plain) + 1 > MAX_WIDTH:
        avail = max(1, MAX_WIDTH - len(f"⚠️ {count} {noun} in '{env}' ():") - 1)
        plain = f"⚠️ {count} {noun} in '{env}' ({_clip(', '.join(scope_parts), avail)}):"
    return plain, "33;1"


def _finding_target_display(finding: dict[str, Any], cap: int) -> str:
    extra_targets = finding.get("targets")
    if extra_targets and len(extra_targets) > 1:
        suffix = f" (+{len(extra_targets) - 1})"
        return _clip(str(finding["target"]), max(1, cap - len(suffix))) + suffix
    return _clip(str(finding["target"]), cap)


def format_findings(
    findings_list: list[dict[str, Any]],
    *,
    env: str,
    issue: str = "all",
    target: str | None = None,
    caller: str | None = None,
    color: bool | None = None,
    limit: int | None = None,
    show_all: bool = False,
) -> str:
    """Format ``catalog show --issues <kind>`` findings within 120 columns."""
    if limit is not None and limit < 0:
        raise ValueError(f"limit must be non-negative, got {limit}")
    use_ansi = use_color(color)
    header, header_code = _format_findings_header(
        findings_list, env=env, issue=issue, target=target, caller=caller
    )
    if not findings_list:
        return _paint(header, header_code, color=use_ansi)
    total = len(findings_list)
    truncated = 0
    if limit is not None and not show_all and total > limit:
        shown_findings = findings_list[:limit]
        truncated = total - limit
    else:
        shown_findings = findings_list
    lines = [_paint(header, header_code, color=use_ansi)]
    if shown_findings:
        headers = ("issue", "target", "kind", "owner", "caller", "via", "detail")
        caps = (14, 24, 6, 12, 22, 13, 39)
        clipped = [
            (
                _clip(str(f["kind"]), caps[0]),
                _finding_target_display(f, caps[1]),
                _clip(str(f["target_kind"]), caps[2]),
                _clip(str(f["owner_team"]), caps[3]),
                _clip(str(f.get("caller") or "-"), caps[4]),
                _clip(str(f.get("via") or "-"), caps[5]),
                _clip(str(f["detail"]), caps[6]),
            )
            for f in shown_findings
        ]
        widths = [max(len(h), *(len(r[i]) for r in clipped)) for i, h in enumerate(headers)]
        # Ensure total line width (3 spaces indent + columns + 2 spaces between cols) <= MAX_WIDTH.
        while 3 + sum(widths) + 2 * (len(widths) - 1) > MAX_WIDTH and widths[-1] > 10:
            widths[-1] -= 1
        clipped = [tuple(_clip(r[i], widths[i]) for i in range(len(widths))) for r in clipped]
        hdr = "   " + "  ".join(_pad(h, widths[i]) for i, h in enumerate(headers))
        lines.append(_paint(hdr, "2", color=use_ansi))
        for r in clipped:
            lines.append("   " + "  ".join(_pad(r[i], widths[i]) for i in range(len(widths))))
    if truncated:
        lines.append(
            _paint(
                f"… and {truncated} more · narrow with --issues <kind> · or use --all",
                "2",
                color=use_ansi,
            )
        )
    return "\n".join(lines)
