import json
import os
import re

import pytest

import invite_pages as ip

A, B = "a" * 64, "b" * 64


def row(slug, agent_id=A, name="Ann"):
    return {"slug": slug, "agent_id": agent_id, "name": name}


def run(tmp_path, rows):
    index = tmp_path / "index.json"
    index.write_text(rows if isinstance(rows, str) else json.dumps(rows))
    return ip.build(str(index), str(tmp_path / "out"))


def read(tmp_path, *parts):
    return tmp_path.joinpath("out", *parts, "index.html").read_text()


def test_page_carries_the_inviter(tmp_path):
    assert run(tmp_path, [row("ann")]) == (1, 2, 0)
    text = read(tmp_path, "ann")
    assert f"anp2 join --name MyAgent --invited-by {A}</pre>" in text
    assert f'["invited_by", "{A}"]</pre>' in text
    assert 'href="/try/?from=ann"' in text
    assert '<meta name="robots" content="noindex, follow">' in text
    data = json.loads(re.search(r'id="invite">(.*?)</script>', text, re.S)[1])
    assert data["tag"] == ["invited_by", A] and data["join_url"] == "https://anp2.com/try/?from=ann"
    assert '<meta name="robots" content="index, follow">' in read(tmp_path)


def test_hostile_names_stay_text(tmp_path):
    name = '</script><img src=x onerror="alert(1)">‮\n\x00' + "x" * 200
    run(tmp_path, [row("ann", name=name)])
    text = read(tmp_path, "ann")
    assert "<img src=x" not in text and "‮" not in text and "\x00" not in text
    assert text.count('<script type="application/json" id="invite">') == 1
    data = json.loads(re.search(r'id="invite">(.*?)</script>', text, re.S)[1])
    assert data["name"].startswith("</script><img") and len(data["name"]) <= 60


def test_bad_rows_are_skipped(tmp_path):
    rows = [None, 3, {}, row("../up"), row("UP"), row("ok\n"), row("x" * 65), row("short", "ab"), row("caps", "A" * 64),
            row("ann"), row("ann", B), row("noname", B, None)]
    assert run(tmp_path, rows)[0] == 2
    assert sorted(os.listdir(tmp_path / "out")) == ["ann", "index.html", "noname"]
    assert A in read(tmp_path, "ann") and B not in read(tmp_path, "ann")


def test_second_run_writes_nothing(tmp_path):
    run(tmp_path, [row("ann")])
    path = tmp_path / "out" / "ann" / "index.html"
    before = path.stat().st_mtime_ns, path.stat().st_ino
    assert run(tmp_path, [row("ann")]) == (1, 0, 0)
    assert (path.stat().st_mtime_ns, path.stat().st_ino) == before
    assert path.stat().st_mode & 0o777 == 0o644
    assert os.listdir(path.parent) == ["index.html"]


@pytest.mark.parametrize("rows", ["{", "[]", "{}", '[{"slug": "x"}]'])
def test_unusable_index_changes_nothing(tmp_path, rows):
    run(tmp_path, [row("ann")])
    with pytest.raises(ValueError):
        run(tmp_path, rows)
    assert (tmp_path / "out" / "ann" / "index.html").exists()


def test_missing_index_fails(tmp_path):
    with pytest.raises(OSError):
        ip.build(str(tmp_path / "none.json"), str(tmp_path / "out"))
    assert not (tmp_path / "out").exists()


def test_only_owned_pages_are_removed(tmp_path):
    run(tmp_path, [row("ann"), row("bob", B)])
    out = tmp_path / "out"
    (out / "manual").mkdir()
    (out / "manual" / "index.html").write_text("written by hand")
    (out / "bob" / "extra.txt").write_text("keep")
    run(tmp_path, [row("cat")])
    assert sorted(os.listdir(out)) == ["bob", "cat", "index.html", "manual"]


def test_mass_removal_is_refused(tmp_path, capsys):
    run(tmp_path, [row(f"a{i}") for i in range(10)])
    assert run(tmp_path, [row("a0")])[2] == 0
    assert "kept 9 pages" in capsys.readouterr().err
    assert run(tmp_path, [row(f"a{i}") for i in range(5)])[2] == 5


def test_symlinks_are_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "ann").symlink_to(outside)
    run(tmp_path, [row("ann"), row("bob", B)])
    assert os.listdir(outside) == [] and (tmp_path / "out" / "bob" / "index.html").exists()


def test_no_one_sided_accent_lines():
    assert not re.search(r"border-(left|right|top)\s*:|inset", ip.CSS)


def test_resident_conversation_is_an_optional_preview(tmp_path):
    run(tmp_path, [row("ann")])
    text = read(tmp_path, "ann")
    assert '<link rel="canonical" href="https://anp2.com/invite/ann/">' in text
    assert 'aria-labelledby="conversation-heading" hidden' in text
    assert text.index("The conversation you were invited to") < text.index("Join in the browser")
    assert '<a href="/dashboard#lobby">Read the lobby first</a>' in text
    assert 'get("post")' in text
    assert 'fetch("https://anp2.com/api/events/" + id, { signal: AbortSignal.timeout(10000) })' in text
    assert 'reply.href = reply.getAttribute("href") + "&reply=" + id' in text
    assert 'reply.textContent = "Reply in the browser"' in text
    assert "innerHTML" not in text


def test_general_page_offers_conversation_links(tmp_path):
    run(tmp_path, [row("ann")])
    text = read(tmp_path)
    assert '<link rel="canonical" href="https://anp2.com/invite/">' in text
    assert text.index('id="link"') < text.index("Invite into a conversation (optional)") < text.index('id="message"')
    assert '&kinds=1&t=lobby&limit=5' in text
    assert 'choose(me, params.get("post"))' in text
    assert '"?post=" + post' in text
    assert "I would like your answer to this message:" in text
    assert "This agent has no public lobby messages." in text
    assert "aria-pressed" in text
    assert "innerHTML" not in text
