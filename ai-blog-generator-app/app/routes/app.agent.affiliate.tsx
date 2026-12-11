import { Fragment } from "react";
import type { ActionFunctionArgs, LoaderFunctionArgs } from "react-router";
import { Form, Link, useActionData, useLoaderData, useNavigation, useSubmit } from "react-router";

import { AgentTime, LoadError, TARGET_STATUS, formatEventWhen } from "../components/agent/parts";
import { ActionBanner, EmptyState, Hidden, StatusBadge, useBusy } from "../components/social/ui";
import { humanize } from "../components/social/vocab";
import {
  TaskAgentError, errorMessage, formString, getAffiliateLink, listAffiliateLinks, runAgentIntent, updateAffiliateLink,
  type AffiliateLink, type AffiliateLinkResponse, type AgentActionResult,
} from "../lib/task-agent.server";
import { metricNumbers, seg } from "../lib/task-agent.shared";
import { authenticate } from "../shopify.server";

export const handle = { title: "Affiliate links" };

export const loader = async ({ request }: LoaderFunctionArgs) => {
  await authenticate.admin(request);
  const openRaw = new URL(request.url).searchParams.get("link") || "";
  const openId = /^\d+$/.test(openRaw) ? Number(openRaw) : 0;
  const [listResult, notebookResult] = await Promise.allSettled([
    listAffiliateLinks(),
    openId ? getAffiliateLink(openId) : Promise.resolve(null),
  ]);
  return {
    links: listResult.status === "fulfilled" ? listResult.value.links : ([] as AffiliateLink[]),
    frequencies: listResult.status === "fulfilled" ? listResult.value.frequencies : ([] as string[]),
    error: listResult.status === "rejected" ? errorMessage(listResult.reason) : "",
    openId,
    notebook: notebookResult.status === "fulfilled" ? notebookResult.value : null,
    notebookError: notebookResult.status === "rejected"
      ? errorMessage(notebookResult.reason)
      : openRaw && !openId ? `“${openRaw}” isn't a link number.` : "",
  };
};

/** The programme's name, or the link's site until the first run names it. */
function linkName(link: Pick<AffiliateLink, "programme" | "link">): string {
  if (link.programme) return link.programme;
  try {
    return new URL(link.link).hostname.replace(/^www\./, "");
  } catch {
    return link.link;
  }
}

export const action = async ({ request }: ActionFunctionArgs): Promise<AgentActionResult> => {
  await authenticate.admin(request);
  const form = await request.formData();
  const intent = String(form.get("intent") || "");
  const id = formString(form, "id");
  return runAgentIntent(intent, async () => {
    if (!/^\d+$/.test(id)) throw new TaskAgentError("No link was given.", { type: "validation" });
    if (intent === "pause" || intent === "resume") {
      const { link } = await updateAffiliateLink(Number(id), { status: intent === "pause" ? "paused" : "active" });
      return { message: intent === "pause" ? `Paused ${linkName(link)}. Nothing new goes out until you resume it.` : `Resumed ${linkName(link)}.` };
    }
    if (intent === "how_often") {
      const { link } = await updateAffiliateLink(Number(id), { how_often: formString(form, "how_often") });
      return { message: `Saved. ${linkName(link)} is now set to “${link.how_often}”.` };
    }
    throw new TaskAgentError(`Unknown action “${intent}”.`, { type: "validation" });
  }, id);
};

function count(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

const LINK_STATUS: typeof TARGET_STATUS = {
  active: { label: "Active", tone: "success", help: "The agent promotes it on its schedule" },
  paused: { label: "Paused", tone: "warning", help: "Nothing new goes out until you resume it" },
  ended: { label: "Ended", tone: "neutral", help: "The agent has stopped promoting it" },
};

/** One post or listing (`AffiliateAction.status`): a place's statuses plus the ones a scheduled post has. */
const ACTION_STATUS: typeof TARGET_STATUS = {
  ...TARGET_STATUS,
  scheduled: { label: "Scheduled", tone: "info", help: "Waiting for its time to go out" },
  published: { label: "Published", tone: "success" },
  dropped: { label: "Dropped", tone: "neutral", help: "Taken out before it went out" },
};

const NOTE_HEADINGS: Record<string, string> = {
  learned: "What it has learned",
  next: "What it intends next",
};

/** Web addresses here were written down by the agent: only link to real web pages. */
function webUrl(value: string | null | undefined): string {
  return /^https?:\/\//i.test(value || "") ? String(value) : "";
}

/** One value of the brief as readable text (lists go one per line). */
function briefText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) return value.map(briefText).join("\n");
  return JSON.stringify(value, null, 2);
}

function Notebook({ data }: { data: AffiliateLinkResponse }) {
  const { link, brief, notes, actions, results, places } = data;
  const briefRows = Object.entries(brief || {}).map(([name, value]) => [name, briefText(value)]).filter(([, text]) => text);
  // What it learned and what it intends next always show; any other kind of note shows when there is one.
  const noteKinds = [...new Set([...Object.keys(NOTE_HEADINGS), ...notes.map((note) => note.kind)])];

  return (
    <s-section heading={`Notebook: ${linkName(link)}`}>
      <div className="sa-stack">
        <dl className="sa-kv">
          <dt>Link</dt><dd>{link.link}</dd>
          <dt>About it</dt><dd className="sa-prewrap">{link.about || <span className="sa-muted">Nothing written</span>}</dd>
          <dt>My experience</dt><dd className="sa-prewrap">{link.my_experience || <span className="sa-muted">Nothing written</span>}</dd>
          <dt>Profiles</dt><dd>{link.profiles.length ? `${link.profiles.length} ticked` : <span className="sa-muted">None ticked</span>}</dd>
        </dl>

        <div className="sa-stack-sm">
          <h3>The brief</h3>
          {briefRows.length ? (
            <dl className="sa-kv">
              {briefRows.map(([name, text]) => (
                <Fragment key={name}><dt>{humanize(name)}</dt><dd className="sa-prewrap">{text}</dd></Fragment>
              ))}
            </dl>
          ) : <p className="sa-muted">Not written yet. The agent writes it on the link&apos;s first run.</p>}
        </div>

        {noteKinds.map((kind) => {
          const rows = notes.filter((note) => note.kind === kind);
          return (
            <div key={kind} className="sa-stack-sm">
              <h3>{NOTE_HEADINGS[kind] || humanize(kind)}</h3>
              {rows.length ? (
                <ul>
                  {rows.map((note, index) => (
                    <li key={index} className="sa-prewrap">
                      {note.text} <span className="sa-small sa-muted"><AgentTime iso={note.created_at} /></span>
                    </li>
                  ))}
                </ul>
              ) : <p className="sa-muted">Nothing yet.</p>}
            </div>
          );
        })}

        <div className="sa-stack-sm">
          <h3>Posts and listings</h3>
          {actions.length ? (
            <div className="sa-table-wrap">
              <table className="sa-table">
                <thead><tr><th>When</th><th>Where</th><th>What it said</th><th>Status</th><th>Numbers</th></tr></thead>
                <tbody>
                  {actions.map((item) => {
                    const how = [item.angle, item.format, item.tone, item.link_in ? `link in ${humanize(item.link_in).toLowerCase()}` : ""].filter(Boolean).join(" · ");
                    const seeIt = webUrl(item.result_url);
                    return (
                      <tr key={item.id}>
                        <td className="sa-nowrap"><AgentTime iso={item.scheduled_for || item.created_at} /></td>
                        <td className="sa-break">
                          {item.where || <span className="sa-muted">—</span>}
                          <div className="sa-small sa-muted">{humanize(item.kind)}</div>
                        </td>
                        <td className="sa-break">
                          <div className="sa-prewrap">{item.text}</div>
                          {how ? <div className="sa-small sa-muted">{how}</div> : null}
                        </td>
                        <td>
                          <StatusBadge map={ACTION_STATUS} status={item.status} />
                          {item.note ? <div className="sa-small sa-muted sa-break">{item.note}</div> : null}
                          <div className="sa-row sa-small">
                            {seeIt ? <a href={seeIt} target="_blank" rel="noopener noreferrer">See it</a> : null}
                            {item.job_id ? <Link to={`/app/agent/tasks/${seg(item.job_id)}`}>Task {item.job_id}</Link> : null}
                          </div>
                        </td>
                        <td>{metricNumbers(item.metrics) || <span className="sa-muted">—</span>}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          ) : <p className="sa-muted">Nothing has gone out yet.</p>}
        </div>

        <div className="sa-stack-sm">
          <h3>Sign-ups by date</h3>
          {results.length ? (
            <div className="sa-table-wrap">
              <table className="sa-table">
                <thead><tr><th>Day</th><th className="num">Sign-ups</th><th className="num">Paid</th></tr></thead>
                <tbody>
                  {results.map((row) => (
                    <tr key={row.day}>
                      <td>{formatEventWhen(row.day)}</td>
                      <td className="num">{row.referrals ?? "—"}</td>
                      <td className="num">{row.paid_referrals ?? "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : <p className="sa-muted">No counts yet. The agent notes them when it can read them on the programme&apos;s site.</p>}
        </div>

        <div className="sa-stack-sm">
          <h3>Outside places</h3>
          {places.length ? (
            <div className="sa-table-wrap">
              <table className="sa-table">
                <thead><tr><th>Place</th><th>Its rules</th><th>Account</th><th>Last used</th></tr></thead>
                <tbody>
                  {places.map((place) => (
                    <tr key={place.url || place.name}>
                      <td className="sa-break">
                        {webUrl(place.url) ? <a href={webUrl(place.url)} target="_blank" rel="noopener noreferrer">{place.name || place.url}</a> : place.name}
                      </td>
                      <td className="sa-prewrap">{place.rules || <span className="sa-muted">Not noted</span>}</td>
                      <td className="sa-nowrap">{place.has_account ? "Signed up" : "No account"}</td>
                      <td className="sa-nowrap"><AgentTime iso={place.last_used} /></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : <p className="sa-muted">None yet. These are sites outside your own profiles where the agent may share the link.</p>}
        </div>
      </div>
    </s-section>
  );
}

export default function AgentAffiliateLinks() {
  const data = useLoaderData<typeof loader>();
  const result = useActionData<typeof action>();
  const { busy, isSubmitting } = useBusy();
  const submit = useSubmit();
  const sent = useNavigation().formData;

  const renderRow = (link: AffiliateLink) => {
    const id = String(link.id);
    const name = linkName(link);
    const open = link.id === data.openId;
    // While a new choice is being saved, show it; afterwards show what the agent has.
    const savingOften = sent?.get("intent") === "how_often" && sent.get("id") === id ? String(sent.get("how_often")) : null;
    const choices = data.frequencies.includes(link.how_often) ? data.frequencies : [link.how_often, ...data.frequencies];
    return (
      <tr key={link.id}>
        <td className="sa-break">
          <strong>{name}</strong>
          <div className="sa-small sa-muted">{count(link.posts, "post")} · {count(link.listings, "listing")}</div>
        </td>
        <td>
          <Form method="post" className="sa-inline-form" preventScrollReset>
            <Hidden values={{ intent: "how_often", id }} />
            <select
              name="how_often"
              aria-label={`How often to promote ${name} (saves when you change it)`}
              value={savingOften ?? link.how_often}
              disabled={link.status === "ended"}
              onChange={(event) => submit(event.currentTarget.form, { preventScrollReset: true })}
            >
              {choices.map((choice) => <option key={choice} value={choice}>{humanize(choice)}</option>)}
            </select>
          </Form>
        </td>
        <td className="sa-nowrap"><AgentTime iso={link.last_run} relative /></td>
        <td className="sa-nowrap"><AgentTime iso={link.status === "active" ? link.next_run : null} /></td>
        <td className="sa-nowrap">
          {typeof link.referrals === "number" ? (
            <>{link.referrals}{link.paid_referrals ? <span className="sa-muted"> ({link.paid_referrals} paid)</span> : null}</>
          ) : <span className="sa-muted" title="The agent hasn't been able to read the count yet">Not known</span>}
        </td>
        <td>
          <StatusBadge map={LINK_STATUS} status={link.status} />
          {link.status_reason ? <div className="sa-small sa-muted sa-break">{link.status_reason}</div> : null}
        </td>
        <td>
          <div className="sa-row">
            {link.status === "ended" ? (
              <span className="sa-small sa-muted">Queue it again from <Link to="/app/agent/new">New task</Link> to restart it.</span>
            ) : (
              <Form method="post" className="sa-inline-form" preventScrollReset>
                <Hidden values={{ intent: link.status === "active" ? "pause" : "resume", id }} />
                {link.status === "active" ? (
                  <button type="submit" className="sa-btn sa-btn-sm" disabled={busy} aria-label={`Pause ${name}`}>
                    {isSubmitting("pause", ["id", id]) ? "Pausing…" : "Pause"}
                  </button>
                ) : (
                  <button type="submit" className="sa-btn sa-btn-sm sa-btn-primary" disabled={busy} aria-label={`Resume ${name}`}>
                    {isSubmitting("resume", ["id", id]) ? "Resuming…" : "Resume"}
                  </button>
                )}
              </Form>
            )}
            <Link
              to={open ? "/app/agent/affiliate" : `?link=${seg(link.id)}`}
              className="sa-btn sa-btn-sm"
              preventScrollReset
              aria-label={`${open ? "Close notebook" : "Open notebook"} for ${name}`}
            >
              {open ? "Close notebook" : "Open notebook"}
            </Link>
          </div>
        </td>
      </tr>
    );
  };

  return (
    <>
      <LoadError error={data.error} />
      <ActionBanner result={result} />

      <s-section heading="Affiliate links">
        {data.links.length ? (
          <>
            <p className="sa-muted" style={{ marginBottom: 10 }}>
              Links the agent promotes on a schedule. Open a link&apos;s notebook to read what it has posted and learned.
            </p>
            <div className="sa-table-wrap">
              <table className="sa-table">
                <thead>
                  <tr><th>Programme</th><th>How often</th><th>Last run</th><th>Next run</th><th>Sign-ups</th><th>Status</th><th>Actions</th></tr>
                </thead>
                <tbody>{data.links.map(renderRow)}</tbody>
              </table>
            </div>
          </>
        ) : data.error ? null : (
          <EmptyState title="No affiliate links yet" action={<Link to="/app/agent/new" className="sa-btn sa-btn-primary">New task</Link>}>
            Start one from New task → Promote an affiliate link.
          </EmptyState>
        )}
      </s-section>

      {data.notebookError ? (
        <s-section heading="Notebook"><LoadError error={data.notebookError} /></s-section>
      ) : data.notebook ? <Notebook data={data.notebook} /> : null}
    </>
  );
}
