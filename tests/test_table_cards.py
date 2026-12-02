"""Tablas Markdown enviadas como tarjeta adaptable (Teams no las muestra en texto)."""

import json
import os
import subprocess
import sys
from pathlib import Path

from table_cards import (
    MAX_CARD_BYTES,
    MarkdownTable,
    card_fits,
    has_table,
    split_tables,
    table_card,
    text_with_monospace_tables,
)
from teams_people import TeamMember, mention_entities

TABLE = (
    "Resumen de leads:\n"
    "| Ejecutivo | Leads | Estado |\n"
    "|:---|---:|:---:|\n"
    "| Ana | 12 | **OK** |\n"
    "| Luis \\| Pedro | 3 | Pendiente |\n"
    "\n"
    "Fuente: Vambe."
)


def test_table_is_split_from_text_in_order():
    segments = split_tables(TABLE)
    assert segments[0] == "Resumen de leads:"
    table = segments[1]
    assert isinstance(table, MarkdownTable)
    assert table.header == ["Ejecutivo", "Leads", "Estado"]
    assert table.alignments == ["left", "right", "center"]
    assert table.rows == [["Ana", "12", "**OK**"], ["Luis | Pedro", "3", "Pendiente"]]
    assert segments[2] == "\nFuente: Vambe."


def test_rows_without_outer_pipes_and_uneven_cells():
    table = split_tables("a | b\n--- | ---\n1 | 2 | 3\n4")[0]
    assert isinstance(table, MarkdownTable)
    # La fila «4» no tiene «|»: termina la tabla.
    assert table.rows == [["1", "2"]]
    assert split_tables("x | y\n--- | ---\n5")[1] == "5"
    assert split_tables("a | b\n--- | ---\n| solo |")[0].rows == [["solo", ""]]


def test_text_with_pipes_but_no_separator_is_not_a_table():
    for text in (
        "Vista previa | Noticias del 19\nlínea normal",
        "| a | b |\n| 1 | 2 |",
        "| solo |\n|---|\n| 1 |",  # una sola columna
        "a | b\n-- | --",  # separador de menos de tres guiones
        "```\n| a | b |\n|---|---|\n```",  # dentro de un bloque de código
        "",
    ):
        assert not has_table(text), text


def test_card_keeps_text_and_tables_in_order():
    card = table_card("## Leads\nIntro\n• uno\n• dos\n" + TABLE)
    assert card["version"] == "1.5" and card["msteams"] == {"width": "Full"}
    kinds = [b["type"] for b in card["body"]]
    assert kinds == ["TextBlock", "TextBlock", "Table", "TextBlock"]
    heading, intro, table, tail = card["body"]
    assert heading["text"] == "Leads" and heading["weight"] == "Bolder"
    assert intro["text"] == "Intro\n\n- uno\n- dos\n\nResumen de leads:"
    assert tail["text"] == "Fuente: Vambe."
    assert table["firstRowAsHeader"] and table["showGridLines"]
    assert [c["horizontalCellContentAlignment"] for c in table["columns"]] == ["left", "right", "center"]
    header, first, second = table["rows"]
    assert [c["items"][0]["text"] for c in header["cells"]] == ["Ejecutivo", "Leads", "Estado"]
    assert all(c["items"][0]["weight"] == "Bolder" for c in header["cells"])
    assert [c["items"][0]["text"] for c in second["cells"]] == ["Luis | Pedro", "3", "Pendiente"]
    assert "weight" not in first["cells"][0]["items"][0]


def test_card_carries_mention_entities():
    member = TeamMember("29:ana", "oid-ana", "Ana Díaz")
    card = table_card("<at>Ana Díaz</at> revisa:\n" + TABLE, mention_entities([member]))
    assert card["msteams"]["entities"] == [
        {"type": "mention", "text": "<at>Ana Díaz</at>", "mentioned": {"id": "29:ana", "name": "Ana Díaz"}}
    ]
    assert card["body"][0]["text"].startswith("<at>Ana Díaz</at>")


def test_large_tables_fall_back_to_monospace_text():
    rows = "\n".join(f"| fila {i} | {'x' * 200} |" for i in range(200))
    big = "| A | B |\n|---|---|\n" + rows
    assert not card_fits(table_card(big))
    assert card_fits(table_card(TABLE))
    text = text_with_monospace_tables(TABLE)
    assert text.startswith("Resumen de leads:\n\n```\n")
    assert "Ejecutivo    | Leads |   Estado\n-------------+-------+----------\n" in text
    assert "Ana          |    12 |     OK\n" in text
    assert "Luis | Pedro |     3 | Pendiente\n" in text
    assert text.endswith("```\n\nFuente: Vambe.")
    assert MAX_CARD_BYTES < 28_000


SRC = Path(__file__).resolve().parents[1] / "src"

SCRIPT = """
import asyncio, json, main
plain = asyncio.run(main.text_with_mentions("Hola\\nmundo", None, "19:x"))
msg = asyncio.run(main.text_with_mentions(%r, None, "19:x"))
att = msg.card.attachments[0]

sent = []
async def fake_send(conversation_id, content, **kwargs):
    if not isinstance(content, str) and rejects:
        raise RuntimeError("BadRequest")
    sent.append((conversation_id, content if isinstance(content, str) else "card", kwargs))
main.app.send = fake_send
rejects = False
asyncio.run(main.send_content("19:x", msg))
rejects = True
asyncio.run(main.send_content("19:y", msg, service_url="https://s/"))
asyncio.run(main.send_content("19:z", "texto"))
print(json.dumps({
    "plain": plain, "type": att.content_type, "body": [b["type"] for b in att.content["body"]],
    "sent": [[c, t[:20], k] for c, t, k in sent],
}))
""" % TABLE


def test_main_sends_tables_as_card_with_text_fallback():
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("TEAMS_", "AGENT_", "KEY_VAULT", "ADMIN_", "CLIENT_", "TENANT_"))
    }
    env.update({"STORAGE_ACCOUNT_NAME": "stfakelocal", "TEAMS_CALLBACK_KEY": "x", "TEAMS_PUBLISH_KEY": "y"})
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT], cwd=SRC, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out == {
        "plain": "Hola\n\nmundo",
        "type": "application/vnd.microsoft.card.adaptive",
        "body": ["TextBlock", "Table", "TextBlock"],
        "sent": [
            ["19:x", "card", {}],
            # Teams rechazó la tarjeta: se reenvía el texto con la tabla monoespaciada.
            ["19:y", "Resumen de leads:\n\n`", {"service_url": "https://s/"}],
            ["19:z", "texto", {}],
        ],
    }
