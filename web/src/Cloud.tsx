import { FormEvent, useCallback, useEffect, useState } from "react";
import { Camera, Cloud, getCloud, removeCamera, requestCode, saveCloud, sendCamera, signIn, signOut } from "./api";

// Watch away from home: sign in once and the cam server adds its cameras to the account by itself, keeps their keys
// and sends them again after a restart. The session and the keys never come back to this page.
export function CloudSettings({ cams }: { cams: Camera[] }) {
  const [cloud, setCloud] = useState<Cloud | null>(null);
  const load = useCallback(() => void getCloud().then(setCloud).catch(() => setCloud(null)), []);
  const live = cams.filter((c) => c.main);
  const waiting = Boolean(cloud?.account?.signed_in && live.some((c) => !cloud.cameras[c.id] && !cloud.errors?.[c.id]));
  useEffect(() => {
    load();
    const t = setInterval(load, waiting ? 1500 : 10000);
    return () => clearInterval(t);
  }, [load, waiting]);
  if (!cloud?.relay || !cloud.account) return null;
  const { account } = cloud;
  return (
    <div className="cloud">
      <h2>Watch away from home</h2>
      {account.signed_in ? (
        <>
          <p className="dim">
            Your cameras are in your tport stream account. Watch them in the app or at{" "}
            <a href="https://tport.stream/console" target="_blank" rel="noreferrer">tport.stream/console</a>. Video is sent
            only while someone watches, or all the time if your plan records.
          </p>
          <SignedIn email={account.email} onChange={load} />
        </>
      ) : (
        <>
          <p className="dim">
            {account.email
              ? `Your sign-in as ${account.email} has ended. Cameras already added keep working. Sign in again to add or remove cameras.`
              : "Sign in with the email you use for tport stream. Every camera found here is then added to your account and remembered after a restart."}
          </p>
          <SignInForm known={account.email} onDone={load} />
          {account.email && <SignedIn email="" onChange={load} />}
        </>
      )}
      {cloud.can_send === false && (
        <p className="msg">
          This computer needs ffmpeg to send video. On Windows run <code>winget install ffmpeg</code>, then start the cam
          server again.
        </p>
      )}
      {account.signed_in && !live.length && <p className="dim">No camera with a picture yet. Check the camera login on the cam server.</p>}
      {live.filter((c) => account.signed_in || cloud.cameras[c.id]).map((c) => (
        <CloudRow key={c.id} cam={c} link={cloud.cameras[c.id]} error={cloud.errors?.[c.id] || ""} signedIn={account.signed_in} onChange={load} />
      ))}
    </div>
  );
}

const text = (e: unknown) => (e instanceof Error ? e.message : String(e));

function SignInForm({ known, onDone }: { known: string; onDone: () => void }) {
  const [email, setEmail] = useState(known);
  const [code, setCode] = useState("");
  const [sent, setSent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setMsg("");
    try {
      if (sent) {
        await signIn(email, code);
        onDone();
      } else {
        await requestCode(email);
        setSent(true);
      }
    } catch (err) {
      setMsg(text(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <form className="signin" onSubmit={submit}>
        <label>
          Email
          <input type="email" required autoComplete="email" value={email} readOnly={sent} onChange={(e) => setEmail(e.target.value)} />
        </label>
        {sent && (
          <label>
            Code from the email
            <input required autoFocus inputMode="numeric" autoComplete="one-time-code" value={code} onChange={(e) => setCode(e.target.value.trim())} />
          </label>
        )}
        <button className="on" disabled={busy}>{sent ? "Sign in" : "Email me a code"}</button>
        {sent && <button type="button" onClick={() => { setSent(false); setCode(""); setMsg(""); }}>Start over</button>}
      </form>
      {msg && <p className="msg" role="status">{msg}</p>}
    </>
  );
}

function SignedIn({ email, onChange }: { email: string; onChange: () => void }) {
  const [msg, setMsg] = useState("");
  const out = () => {
    if (confirm("Sign out? The cameras this cam server added stop sending until someone signs in here again."))
      signOut().then(onChange).catch((e) => setMsg(text(e)));
  };
  return (
    <div className="who">
      {email && <span>Signed in as {email}</span>}
      <button onClick={out}>Sign out</button>
      {msg && <span className="msg">{msg}</span>}
    </div>
  );
}

const STATUS: Record<string, string> = {
  pushing: "Sending now",
  "waiting for a viewer": "Ready to watch",
  retrying: "Connecting again",
  off: "Off",
};

type RowProps = { cam: Camera; link?: Cloud["cameras"][string]; error: string; signedIn: boolean; onChange: () => void };

function CloudRow({ cam, link, error, signedIn, onChange }: RowProps) {
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const act = (p: Promise<void>) => {
    setBusy(true);
    setMsg("");
    p.catch((e) => setMsg(text(e))).finally(() => { setBusy(false); onChange(); });
  };
  const on = link && link.enabled && !link.removed;
  const save = (quality: string, enabled: boolean) => act(saveCloud(cam.id, { stream_id: link!.stream_id, key: "", quality, enabled }));
  const remove = () => {
    if (confirm(`Remove ${cam.name} from your account? Its cloud recordings and events are deleted too.`)) act(removeCamera(cam.id));
  };
  const problem = msg || (on ? "" : error);
  const state = !link ? (error ? "Not added" : "Adding…") : link.removed ? "Removed from your account" : link.enabled ? STATUS[link.status] || link.status : "Stopped";
  return (
    <div className="cloudrow">
      <b>{cam.name}</b>
      <span className="dim">{state}</span>
      {on && (
        <select aria-label={`Quality for ${cam.name}`} value={link.quality} disabled={busy} onChange={(e) => save(e.target.value, true)}>
          <option value="sub">720p or less</option>
          <option value="main">Full quality (if your plan has it)</option>
        </select>
      )}
      {on && <button disabled={busy} onClick={() => save(link.quality, false)}>Stop</button>}
      {!on && (link || error) && (signedIn || (link && !link.removed)) && <button disabled={busy} onClick={() => act(sendCamera(cam.id))}>Send</button>}
      {link?.added && !link.removed && signedIn && <button disabled={busy} onClick={remove}>Remove</button>}
      {problem && <span className="msg" role="status">{problem}</span>}
    </div>
  );
}
