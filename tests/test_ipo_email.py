import main


def test_ipo_email_skips_and_sends(monkeypatch):
    calls = []

    class Resp:
        def raise_for_status(self):
            pass

    monkeypatch.setattr(main.httpx, "post", lambda url, **kw: calls.append(kw) or Resp())
    monkeypatch.setenv("SENDGRID_API_KEY", "k")
    monkeypatch.setenv("SENDGRID_FROM_EMAIL", "from@x.com")

    main.send_ipo_applied_email(None, ["ABC Ltd"], 20)  # no user email
    main.send_ipo_applied_email("u@x.com", [], 20)  # nothing applied
    assert calls == []

    main.send_ipo_applied_email("u@x.com", ["ABC Ltd", "XYZ Hydro"], 20)
    body = calls[0]["json"]
    assert body["personalizations"][0]["to"][0]["email"] == "u@x.com"
    assert "ABC Ltd: 20 units" in body["content"][0]["value"]
    assert "XYZ Hydro" in body["content"][1]["value"]

    main.send_ipo_applied_email("u@x.com", ["<b>&Co"], 20)
    assert "&lt;b&gt;&amp;Co" in calls[-1]["json"]["content"][1]["value"]  # escaped

    monkeypatch.setattr(main.httpx, "post", lambda *a, **k: 1 / 0)
    main.send_ipo_applied_email("u@x.com", ["ABC Ltd"], 20)  # must not raise
