import { useRef, useState } from "react";
import { sendFeedback, type FeedbackPage } from "../api";

// 24.9: feedback form + soft waitlist (the 20.0 founder-pricing question). A native
// <dialog> gives focus trapping, Escape and the backdrop for free.
const PAY = [["yes", "Yes"], ["maybe", "Maybe"], ["no", "No"]] as const;

export default function Feedback({ page, steamId, className, style }: {
  page: FeedbackPage; steamId?: string; className?: string; style?: React.CSSProperties;
}) {
  const dlg = useRef<HTMLDialogElement>(null);
  const [message, setMessage] = useState("");
  const [pay, setPay] = useState("");
  const [email, setEmail] = useState("");
  const [state, setState] = useState<"idle" | "sending" | "sent">("idle");
  const [err, setErr] = useState("");

  const open = () => { setErr(""); if (state === "sent") { setState("idle"); setMessage(""); setPay(""); setEmail(""); } dlg.current?.showModal(); };
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setState("sending"); setErr("");
    try {
      await sendFeedback({ message, would_pay: pay || null, email: email.trim() || null, steam_id: steamId ?? null, page });
      setState("sent");
    } catch (x) {
      setErr(x instanceof Error ? x.message : "Couldn't send that — please try again.");
      setState("idle");
    }
  };

  return (
    <>
      <button type="button" className={className} style={style} onClick={open}>Feedback</button>
      <dialog ref={dlg} className="fb" aria-labelledby="fb-title"
        onClick={(e) => { if (e.target === dlg.current) dlg.current.close(); }}>
        {state === "sent" ? (
          <div className="fb-body">
            <h2 id="fb-title" className="fb-title">Thanks — that really helps.</h2>
            <p className="fb-note">Every message is read. {email.trim() ? "We'll only email you about founder pricing." : ""}</p>
            <div className="fb-actions"><button type="button" className="fb-send" onClick={() => dlg.current?.close()}>Close</button></div>
          </div>
        ) : (
          <form className="fb-body" onSubmit={submit}>
            <h2 id="fb-title" className="fb-title">Tell me what you think</h2>
            <label className="fb-label" htmlFor="fb-msg">What confused you, broke, or was missing?</label>
            <textarea id="fb-msg" className="fb-input" rows={4} maxLength={1000} required autoFocus
              value={message} onChange={(e) => setMessage(e.target.value)} />
            <fieldset className="fb-pay">
              <legend className="fb-label">Would you pay $4.99/mo for missable warnings + unlimited questions?</legend>
              {PAY.map(([v, label]) => (
                <label key={v} className={pay === v ? "on" : ""}>
                  <input type="radio" name="fb-pay" value={v} checked={pay === v} onChange={() => setPay(v)} />{label}
                </label>
              ))}
            </fieldset>
            <label className="fb-label" htmlFor="fb-email">Email, for founder pricing ($49 lifetime, first 500) <span className="fb-opt">optional</span></label>
            <input id="fb-email" className="fb-input" type="email" maxLength={254} autoComplete="email"
              value={email} onChange={(e) => setEmail(e.target.value)} placeholder="you@example.com" />
            <p className="fb-note">We'll only email you about founder pricing · <a href="/privacy" target="_blank" rel="noopener">Privacy</a></p>
            {err && <p className="fb-err" role="alert">{err}</p>}
            <div className="fb-actions">
              <button type="button" className="fb-cancel" onClick={() => dlg.current?.close()}>Cancel</button>
              <button type="submit" className="fb-send" disabled={state === "sending" || !message.trim()}>
                {state === "sending" ? "Sending…" : "Send"}
              </button>
            </div>
          </form>
        )}
      </dialog>
    </>
  );
}
