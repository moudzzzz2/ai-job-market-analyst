from jma import extract, textproc


def run(raw, html=False):
    text, _, sections = textproc.build(raw, html)
    return text, extract.extract(text, sections)


def levels(ev):
    return {(e.skill, e.level) for e in ev}


def test_worked_fixture_levels():
    _, ev = run("Python is required. Experience building RAG pipelines is preferred.")
    assert levels(ev) == {("Python", "required"), ("RAG", "preferred")}
    _, ev = run("Python is required. Prior RAG experience is not required.")
    assert ("Python", "required") in levels(ev) and ("RAG", "negated") in levels(ev)
    _, ev = run("Build RAG pipelines using Python.")
    assert levels(ev) == {("RAG", "mentioned"), ("Python", "mentioned")}
    _, ev = run("Fine-tuning experience is required. Python is preferred.")
    assert levels(ev) == {("Fine-tuning", "required"), ("Python", "preferred")}


def test_word_boundaries_and_aliases():
    _, ev = run("We like Pythonic style and JavaScript. Postgres and PostgreSQL both.")
    assert {e.skill for e in ev} == {"JavaScript", "PostgreSQL"}
    _, ev = run("Experience with Postgres is required.")
    assert levels(ev) == {("PostgreSQL", "required")}


def test_heading_sections_drive_level():
    raw = "<h3>Requirements</h3><ul><li>Kubernetes</li></ul><h3>Nice to have</h3><ul><li>Terraform</li></ul><p>We use Docker.</p>"
    _text, ev = run(raw, html=True)
    assert levels(ev) == {("Kubernetes", "required"), ("Terraform", "preferred"),
                          ("Docker", "preferred")}  # Docker sits in the preferred section


def test_escaped_html_and_unicode_offsets():
    raw = "&lt;p&gt;Café ☕ 日本語 – we need Python and LLMs.&lt;/p&gt;"
    text, ev = run(raw, html=True)
    assert "<" not in text
    for e in ev:
        assert text[e.match_start:e.match_end].lower() in {"python", "llms"}
        assert text[e.quote_start:e.quote_end] == "Café ☕ 日本語 – we need Python and LLMs."


def test_react_verb_not_skill():
    _, ev = run("You will react quickly. Experience with React is required.")
    assert [e.skill for e in ev] == ["React"]


def test_plain_text_headings():
    _, ev = run("About us\nWe build things.\nRequirements:\n- Python\n- Docker\n")
    assert levels(ev) == {("Python", "required"), ("Docker", "required")}


def test_lever_style_headings_classified():
    for h, kind in [("What We Require", "requirements"), ("Requirements", "requirements"),
                    ("Skills You'll Need to Bring", "requirements"), ("Nice to Haves", "preferred"),
                    ("Preferred Qualifications", "preferred"), ("Core Responsibilities", "responsibilities"),
                    ("Benefits", "other"), ("Life at Acme", "other")]:
        assert textproc.classify_heading(h) == kind, h
    _, ev = run("<h3>What We Require</h3><ul><li>Kubernetes</li></ul>", html=True)
    assert levels(ev) == {("Kubernetes", "required")}
