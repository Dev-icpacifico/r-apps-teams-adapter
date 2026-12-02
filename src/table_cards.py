"""Tablas Markdown como tarjeta adaptable.

Teams no muestra tablas Markdown en el texto de un bot ni en los TextBlock
de una tarjeta. Un mensaje que trae una tabla con separador (``|---|---|``)
se envía como una tarjeta adaptable 1.5: el texto en TextBlock y cada tabla
como elemento ``Table``, en el mismo orden del mensaje (decisión del
usuario, 01/12/2026).

Si la tarjeta supera el tamaño que Teams acepta, el mensaje se envía como
texto y cada tabla queda como bloque monoespaciado con columnas alineadas.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Union

from teams_people import teams_text

CARD_CONTENT_TYPE = "application/vnd.microsoft.card.adaptive"

# Teams rechaza actividades de más de ~28 KB; se deja margen para el sobre.
MAX_CARD_BYTES = 24_000

_SEPARATOR_CELL = re.compile(r"^\s*(:?)-{3,}(:?)\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")


@dataclass(frozen=True)
class MarkdownTable:
    header: list[str]
    alignments: list[str]  # "left", "center" o "right"
    rows: list[list[str]]


Segment = Union[str, MarkdownTable]


def _split_row(line: str) -> list[str]:
    """Celdas de una fila ``| a | b |``; respeta ``\\|`` dentro de una celda."""
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    cells, current, i = [], [], 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body) and body[i + 1] == "|":
            current.append("|")
            i += 2
            continue
        if ch == "|":
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
        i += 1
    cells.append("".join(current).strip())
    return cells


def _alignments(separator: str) -> list[str] | None:
    if "|" not in separator:
        return None
    cells = _split_row(separator)
    result = []
    for cell in cells:
        match = _SEPARATOR_CELL.match(cell)
        if not match:
            return None
        left, right = match.group(1), match.group(2)
        result.append("center" if left and right else "right" if right else "left")
    return result


def _is_row(line: str) -> bool:
    return "|" in line and bool(line.strip())


def split_tables(text: str) -> list[Segment]:
    """Separa el texto en tramos de texto y tablas, en orden. Una tabla
    necesita encabezado, separador con el mismo número de columnas (al menos
    dos) y se extiende mientras las líneas tengan ``|``. Las tablas dentro de
    bloques de código se dejan como texto."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    segments: list[Segment] = []
    buffer: list[str] = []
    in_fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if _FENCE.match(line):
            in_fence = not in_fence
        if not in_fence and i + 1 < len(lines) and _is_row(line):
            align = _alignments(lines[i + 1])
            header = _split_row(line)
            if align and len(header) == len(align) >= 2:
                rows = []
                j = i + 2
                while j < len(lines) and _is_row(lines[j]):
                    cells = _split_row(lines[j])
                    cells = (cells + [""] * len(header))[: len(header)]
                    rows.append(cells)
                    j += 1
                if buffer:
                    segments.append("\n".join(buffer))
                    buffer = []
                segments.append(MarkdownTable(header, align, rows))
                i = j
                continue
        buffer.append(line)
        i += 1
    if buffer:
        segments.append("\n".join(buffer))
    return segments


def has_table(text: str) -> bool:
    return any(isinstance(s, MarkdownTable) for s in split_tables(text))


def _text_blocks(text: str) -> list[dict[str, Any]]:
    """TextBlock no admite encabezados Markdown: se muestran en negrita."""
    blocks: list[dict[str, Any]] = []
    pending: list[str] = []

    def flush() -> None:
        body = teams_text("\n".join(pending)).strip()
        if body:
            blocks.append({"type": "TextBlock", "text": body, "wrap": True})
        pending.clear()

    for line in text.split("\n"):
        heading = _HEADING.match(line)
        if heading:
            flush()
            size = "Large" if len(heading.group(1)) == 1 else "Medium" if len(heading.group(1)) == 2 else "Default"
            blocks.append({"type": "TextBlock", "text": heading.group(2), "wrap": True, "weight": "Bolder", "size": size})
        else:
            pending.append(line)
    flush()
    return blocks


def _cell(text: str, header: bool) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "TextBlock", "text": text, "wrap": True}
    if header:
        block["weight"] = "Bolder"
    return {"type": "TableCell", "items": [block]}


def _table_element(table: MarkdownTable) -> dict[str, Any]:
    return {
        "type": "Table",
        "firstRowAsHeader": True,
        "showGridLines": True,
        "gridStyle": "accent",
        "columns": [{"width": 1, "horizontalCellContentAlignment": a} for a in table.alignments],
        "rows": [
            {"type": "TableRow", "style": "accent", "cells": [_cell(c, True) for c in table.header]},
            *({"type": "TableRow", "cells": [_cell(c, False) for c in row]} for row in table.rows),
        ],
    }


def table_card(text: str, entities: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Tarjeta 1.5 de ancho completo con el texto y las tablas en orden.
    ``entities`` son las menciones (``<at>Nombre</at>``) que aparecen en el texto."""
    body: list[dict[str, Any]] = []
    for segment in split_tables(text):
        if isinstance(segment, MarkdownTable):
            body.append(_table_element(segment))
        else:
            body.extend(_text_blocks(segment))
    msteams: dict[str, Any] = {"width": "Full"}
    if entities:
        msteams["entities"] = entities
    return {
        "type": "AdaptiveCard",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "version": "1.5",
        "body": body,
        "msteams": msteams,
    }


def card_fits(card: dict[str, Any]) -> bool:
    return len(json.dumps(card, ensure_ascii=False).encode("utf-8")) <= MAX_CARD_BYTES


def _monospace(table: MarkdownTable) -> str:
    # En un bloque de código el Markdown se vería literal: se quitan las negritas.
    rows = [[re.sub(r"(\*\*|__)", "", c) for c in r] for r in (table.header, *table.rows)]
    widths = [max(len(r[c]) for r in rows) for c in range(len(table.header))]

    def fmt(row: list[str]) -> str:
        return " | ".join(
            cell.rjust(w) if a == "right" else cell.center(w) if a == "center" else cell.ljust(w)
            for cell, w, a in zip(row, widths, table.alignments)
        ).rstrip()

    lines = [fmt(rows[0]), "-+-".join("-" * w for w in widths), *(fmt(r) for r in rows[1:])]
    return "```\n" + "\n".join(lines) + "\n```"


def text_with_monospace_tables(text: str) -> str:
    """Respaldo en texto: tablas como bloque monoespaciado y el resto ajustado
    con ``teams_text``."""
    parts = []
    for segment in split_tables(text):
        if isinstance(segment, MarkdownTable):
            parts.append(_monospace(segment))
        else:
            body = teams_text(segment).strip()
            if body:
                parts.append(body)
    return "\n\n".join(parts)
