import type { ReactNode } from "react";
import type { ActionFunctionArgs, LoaderFunctionArgs } from "react-router";
import { Form, Link, useActionData, useLoaderData } from "react-router";

import { taskTypeLabel, LoadError } from "../components/agent/parts";
import { ActionBanner, Badge, Banner, Card, EmptyState, Field, Hidden, useBusy } from "../components/social/ui";
import {
  TaskAgentError, errorMessage, formFieldValues, formString, runAgentIntent, taFetch,
  type AgentActionResult, type JobActionResponse, type JobResponse, type PreviewResponse, type Template,
  type TemplateField, type TemplatesResponse,
} from "../lib/task-agent.server";
import { seg, tickedValues } from "../lib/task-agent.shared";
import { authenticate } from "../shopify.server";

export const handle = { title: "New task" };

/** The task being copied (`?clone=<jobId>`) or changed (`?edit=<jobId>`): its template, title and the values it
 * was created with. Editing keeps the task's number and is only for tasks that haven't started (queued, failed or
 * cancelled); a running or finished task can only be cloned. */
type CloneInfo = {
  id: number;
  /** "edit" saves over the same task; "clone" queues a new one. */
  mode: "clone" | "edit";
  /** The task's status when the page loaded (edit mode): a failed or cancelled one starts over when saved. */
  status: string;
  templateKey: string;
  title: string;
  priority: number;
  /** Null when the task is older than cloning, so its values weren't kept. */
  values: Record<string, string> | null;
  error: string;
};

/** A saved template value → the text to put back in its box (lists go one per line). */
function cloneValue(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) return value.map((item) => (typeof item === "string" ? item : JSON.stringify(item))).join("\n");
  return JSON.stringify(value);
}

const EDITABLE_STATUSES = new Set(["queued", "failed", "cancelled", "done"]);

async function loadClone(raw: string, mode: CloneInfo["mode"]): Promise<CloneInfo> {
  const id = /^\d+$/.test(raw) ? Number(raw) : 0;
  const empty: CloneInfo = { id, mode, status: "", templateKey: "", title: "", priority: 0, values: null, error: "" };
  if (!id) return { ...empty, error: `“${raw}” isn't a task number.` };
  try {
    const { job } = await taFetch<JobResponse>(`/jobs/${seg(id)}`);
    const verb = mode === "edit" ? "edited" : "copied";
    if (!job.template_key) return { ...empty, error: `Task ${id} wasn't made from a template, so it can't be ${verb}.` };
    if (mode === "edit" && !EDITABLE_STATUSES.has(job.status)) {
      return { ...empty, status: job.status, error: `Task ${id} is running, so it can't be edited. Clone it to make a changed copy.` };
    }
    const saved = job.template_values && typeof job.template_values === "object" ? job.template_values : null;
    // Only a title Joe typed is copied ("_title"); a made-up one would name the old event.
    const typedTitle = saved && typeof saved._title === "string" ? saved._title : "";
    return {
      ...empty,
      status: job.status,
      templateKey: job.template_key,
      title: typedTitle,
      priority: Number.isInteger(job.priority) ? job.priority : 0,
      values: saved ? Object.fromEntries(Object.entries(saved).map(([name, value]) => [name, cloneValue(value)])) : null,
    };
  } catch (error) {
    return { ...empty, error: errorMessage(error) };
  }
}

export const loader = async ({ request }: LoaderFunctionArgs) => {
  await authenticate.admin(request);
  const params = new URL(request.url).searchParams;
  const editRaw = (params.get("edit") || "").trim();
  const cloneRaw = editRaw || (params.get("clone") || "").trim();
  const [templatesResult, clone] = await Promise.all([
    taFetch<TemplatesResponse>("/templates").then(
      (data) => ({ data, error: "" }),
      (error: unknown) => ({ data: null, error: errorMessage(error) }),
    ),
    cloneRaw ? loadClone(cloneRaw, editRaw ? "edit" : "clone") : Promise.resolve(null),
  ]);
  // Cloning picks the old task's template, whatever ?template= says. Editing starts there too, but another template
  // of the same kind can be picked (the agent refuses a different kind).
  const selectedKey = clone?.mode === "edit" ? params.get("template") || clone.templateKey : clone?.templateKey || params.get("template") || "";
  if (!templatesResult.data) {
    return { templates: [] as Template[], taskTypes: [] as TemplatesResponse["task_types"], selectedKey, clone, error: templatesResult.error };
  }
  const templates = templatesResult.data.templates.filter((template) => template.enabled);
  return { templates, taskTypes: templatesResult.data.task_types, selectedKey, clone, error: "" };
};

type NewTaskResult = AgentActionResult & { preview?: PreviewResponse };

export const action = async ({ request }: ActionFunctionArgs): Promise<NewTaskResult | Response> => {
  const { redirect } = await authenticate.admin(request);
  const form = await request.formData();
  const intent = String(form.get("intent") || "");
  const templateKey = formString(form, "template_key");
  const values = formFieldValues(form);

  if (intent === "preview") {
    try {
      const preview = await taFetch<PreviewResponse>("/templates/preview", { body: { template_key: templateKey, values } });
      return {
        ok: true,
        intent,
        preview,
        message: preview.missing.length ? "" : "This is exactly what the agent will be asked.",
      };
    } catch (error) {
      return { ok: false, intent, error: errorMessage(error, "The preview didn't work.") };
    }
  }

  if (intent === "queue") {
    let jobId = 0;
    const result = await runAgentIntent(intent, async () => {
      const title = formString(form, "title");
      const priorityRaw = formString(form, "priority") || "0";
      const priority = Number(priorityRaw);
      if (!Number.isInteger(priority)) throw new TaskAgentError(`Priority must be a whole number (got “${priorityRaw}”).`);
      const cloneOf = formString(form, "clone_of");
      const editOf = formString(form, "edit_of");
      for (const raw of [cloneOf, editOf]) {
        if (raw && !/^\d+$/.test(raw)) throw new TaskAgentError(`“${raw}” isn't a task number.`);
      }
      const body = { template_key: templateKey, values, ...(title ? { title } : {}), priority };
      const saved = editOf
        ? await taFetch<JobActionResponse>(`/jobs/${seg(Number(editOf))}/edit`, { body })
        : await taFetch<JobActionResponse>("/jobs", { body: { ...body, ...(cloneOf ? { clone_of: Number(cloneOf) } : {}) } });
      jobId = saved.job.id;
      return { message: saved.message };
    });
    if (result.ok && jobId) return redirect(`/app/agent/tasks/${jobId}`);
    return result;
  }

  return { ok: false, intent, error: `Unknown action “${intent}”.` };
};

function TemplatePicker({ templates, selectedKey, editId }: { templates: Template[]; selectedKey: string; editId?: number }) {
  const link = (key: string) => `?template=${encodeURIComponent(key)}${editId ? `&edit=${seg(editId)}` : ""}`;
  return (
    <div className="sa-grid">
      {templates.map((template) => {
        const selected = template.key === selectedKey;
        return (
          <Card key={template.key} accent={selected ? "info" : undefined}>
            <div className="sa-stack-sm">
              <div className="sa-row">
                <strong>{template.name}</strong>
                {!template.builtin ? <Badge tone="magic">Yours</Badge> : null}
              </div>
              <span className="sa-small sa-muted">{taskTypeLabel(template.task_type)}</span>
              {template.description ? <p className="sa-small">{template.description}</p> : null}
              <div>
                {selected
                  ? <Badge tone="info">Selected</Badge>
                  : <Link to={link(template.key)} className="sa-btn sa-btn-sm" preventScrollReset>Use this</Link>}
              </div>
            </div>
          </Card>
        );
      })}
    </div>
  );
}

/** A blank whose default is "yes" or "no" is a yes/no question: show a choice instead of a text box. */
function isYesNo(field: TemplateField): boolean {
  return /^(yes|no)$/i.test((field.default ?? "").trim());
}

/** The choice to start on: the saved/default value when it's still offered, else the first one (or none when optional). */
function startingOption(field: TemplateField, value: string): string {
  const options = field.options || [];
  const offered = (candidate: string) => options.some((option) => option.value === candidate);
  if (value && offered(value)) return value;
  if (field.default && offered(field.default)) return field.default;
  return field.required ? options[0]?.value ?? "" : "";
}

/** Tick boxes for a field with `multiple`: one per choice, in a group named by the field's label. */
function TickBoxes({ field, value, label, help, error }: {
  field: TemplateField; value: string; label: ReactNode; help?: string; error?: string;
}) {
  const name = `field:${field.name}`;
  const ticked = tickedValues(value);
  return (
    <fieldset className="sa-fieldset" style={{ gridColumn: "1 / -1" }}>
      <legend>{label}</legend>
      <div className="sa-stack-sm">
        {/* Sent even with nothing ticked, so "none" reaches the agent instead of the field's usual choices. */}
        <input type="hidden" name={name} value="" />
        {field.options?.length ? (
          <div className="sa-grid">
            {field.options.map((option) => (
              <label key={option.value} className="sa-check">
                <input type="checkbox" name={name} value={option.value} defaultChecked={ticked.includes(option.value)} />
                <span>{option.label || option.value}</span>
              </label>
            ))}
          </div>
        ) : <span className="sa-small sa-muted">No profiles are connected yet.</span>}
        {help ? <span className="sa-help">{help}</span> : null}
        {error ? <span className="sa-error-text">{error}</span> : null}
      </div>
    </fieldset>
  );
}

function FieldInput({ field, value }: { field: TemplateField; value: string }) {
  const name = `field:${field.name}`;
  if (field.options) {
    if (!field.options.length) {
      return (
        <span className="sa-error-text">
          Nothing to choose yet. <Link to="/app/agent/settings#event-types">Add an event type in Settings first</Link>.
        </span>
      );
    }
    return (
      <select name={name} defaultValue={startingOption(field, value)} required={field.required} aria-required={field.required}>
        {!field.required ? <option value="">None</option> : null}
        {field.options.map((option) => <option key={option.value} value={option.value}>{option.label || option.value}</option>)}
      </select>
    );
  }
  if (field.multiline) {
    return <textarea name={name} rows={4} defaultValue={value} required={field.required} aria-required={field.required} />;
  }
  if (isYesNo(field)) {
    return (
      <select name={name} defaultValue={/^n/i.test(value.trim()) ? "no" : "yes"}>
        <option value="yes">Yes</option>
        <option value="no">No</option>
      </select>
    );
  }
  return <input type="text" name={name} defaultValue={value} required={field.required} aria-required={field.required} />;
}

function TaskForm({ template, result, clone }: { template: Template; result?: NewTaskResult; clone: CloneInfo | null }) {
  const { busy, isSubmitting } = useBusy();
  const preview = result?.intent === "preview" ? result.preview : undefined;
  const missing = new Set(preview?.missing || []);
  const valueFor = (field: TemplateField) => clone?.values?.[field.name] ?? field.default ?? "";

  return (
    <Form method="post" className="sa-stack" key={`${template.key}:${clone?.id || ""}`}>
      <Hidden values={{ template_key: template.key, ...(clone ? { [clone.mode === "edit" ? "edit_of" : "clone_of"]: clone.id } : {}) }} />
      {template.fields.length ? (
        <div className="sa-grid-2">
          {template.fields.map((field) => {
            const value = valueFor(field);
            // A copied task's choice that's no longer offered (switched off or deleted): say so, don't swap it silently.
            const copied = clone?.values?.[field.name] || "";
            const copiedValues = field.multiple ? tickedValues(copied) : copied ? [copied] : [];
            const gone = field.options?.length ? copiedValues.filter((item) => !field.options?.some((option) => option.value === item)) : [];
            const label = <>{field.label}{field.required ? <span className="sa-error-text"> *</span> : <span className="sa-muted"> (optional)</span>}</>;
            const help = gone.length
              ? `The copied task used “${gone.join("”, “")}”, which isn't available any more (switched off or deleted).${field.multiple ? "" : " Pick one."}`
              : undefined;
            const error = missing.has(field.name) ? "Please fill this in." : undefined;
            if (field.multiple) return <TickBoxes key={field.name} field={field} value={value} label={label} help={help} error={error} />;
            const box = (
              <Field key={field.name} label={label} help={help} error={error}>
                <FieldInput field={field} value={value} />
              </Field>
            );
            // Lists of links, accounts and notes get the full width.
            return field.multiline ? <div key={field.name} style={{ gridColumn: "1 / -1" }}>{box}</div> : box;
          })}
        </div>
      ) : (
        <p className="sa-muted">This template has no blanks to fill in — it&apos;s ready to queue.</p>
      )}

      <details open={Boolean(clone?.title)}>
        <summary className="sa-small">More options</summary>
        <div className="sa-grid-2" style={{ marginTop: 8 }}>
          <Field
            label="Task name (optional)"
            help={clone?.title
              ? clone.mode === "edit"
                ? "Change it if it no longer fits, or clear it to name the task from the details above."
                : `Copied from task ${clone.id}. Change it if it no longer fits, or clear it to name it from the details above.`
              : "Shown in the task list. Leave blank to name it from the details above."}
          >
            <input type="text" name="title" maxLength={120} defaultValue={clone?.title || ""} />
          </Field>
          <Field label="Priority" help="Higher numbers run first. 0 is normal.">
            <input type="number" name="priority" defaultValue={clone?.priority ?? 0} min={-10} max={10} step={1} />
          </Field>
        </div>
      </details>

      {preview ? (
        <Card muted>
          <div className="sa-stack-sm">
            <strong>The agent will be asked:</strong>
            <div className="sa-prewrap">{preview.prompt}</div>
            {preview.missing.length ? (
              <span className="sa-error-text sa-small">Still to fill in: {preview.missing.join(", ")}</span>
            ) : null}
          </div>
        </Card>
      ) : null}

      <div className="sa-form-actions">
        <button type="submit" name="intent" value="queue" className="sa-btn sa-btn-primary" disabled={busy}>
          {clone?.mode === "edit"
            ? isSubmitting("queue") ? "Saving…" : clone.status === "queued" || clone.status === "done" ? "Save changes" : "Save and queue again"
            : isSubmitting("queue") ? "Queuing…" : "Queue task"}
        </button>
        <button type="submit" name="intent" value="preview" className="sa-btn" disabled={busy} formNoValidate>
          {isSubmitting("preview") ? "Building preview…" : "Preview"}
        </button>
        <span className="sa-small sa-muted">
          {clone?.mode === "edit"
            ? clone.status === "done"
              ? "Saving doesn't start it. Its next run uses the new details."
              : `Task ${clone.id} keeps its number${clone.status === "queued" ? "" : " and starts over with the new details"}.`
            : "Tasks run one at a time, in the background. You can leave this page."}
        </span>
      </div>
    </Form>
  );
}

/** What happened when copying `?clone=` or opening `?edit=` (shown above the form). */
function CloneNote({ clone, selected }: { clone: CloneInfo; selected: Template | null }) {
  const task = <Link to={`/app/agent/tasks/${seg(clone.id)}`}>task {clone.id}</Link>;
  const verb = clone.mode === "edit" ? "edit" : "copy";
  if (clone.error) {
    return (
      <Banner tone="warning" title={clone.id ? `Couldn't ${verb} task ${clone.id}` : `Couldn't ${verb} that task`}>
        {clone.error}
        {clone.mode === "edit" && clone.id && clone.status && !EDITABLE_STATUSES.has(clone.status) ? (
          <> <Link to={`/app/agent/new?clone=${seg(clone.id)}`}>Clone it</Link>.</>
        ) : null}
      </Banner>
    );
  }
  if (!selected) {
    return (
      <Banner tone="warning" title={`Couldn't ${verb} task ${clone.id}`}>
        Its template (“{clone.templateKey}”) is switched off or was deleted. Turn it back on in{" "}
        <Link to="/app/agent/templates">Templates</Link>, or pick another template below.
      </Banner>
    );
  }
  if (!clone.values) {
    return (
      <Banner tone="warning">
        Picked the same template as {task}, but its details couldn&apos;t be {clone.mode === "edit" ? "loaded" : "copied"} (it&apos;s an older task). Fill them in again below.
      </Banner>
    );
  }
  if (clone.mode === "edit") {
    return (
      <Banner tone="info" title={`Editing ${clone.status === "queued" ? "" : `${clone.status} `}task ${clone.id}`}>
        {clone.status === "queued"
          ? <>It hasn&apos;t started yet. Change what you need and save; it keeps its place in the queue.</>
          : clone.status === "done"
          ? <>Change what the next run should do and save. This run&apos;s result stays, and it starts when you press Run again or at its daily time.</>
          : <>Change what went wrong and save: it goes back in the queue and starts over (its old steps stay in the log).</>}
        {" "}<Link to={`/app/agent/tasks/${seg(clone.id)}`}>Back to the task</Link>
      </Banner>
    );
  }
  return <Banner tone="info">Copied from {task}. Change what&apos;s different (e.g. the event links) and queue it.</Banner>;
}

export default function AgentNewTask() {
  const { templates, selectedKey, clone, error } = useLoaderData<typeof loader>();
  const result = useActionData<typeof action>() as NewTaskResult | undefined;
  const selected = templates.find((template) => template.key === selectedKey) || null;
  // Only copy values into the template they came from (editing with another template starts from its defaults).
  const cloneForForm = clone && !clone.error && selected
    ? clone.templateKey === selected.key ? clone : clone.mode === "edit" ? { ...clone, values: null, title: "" } : null
    : null;

  if (!templates.length) {
    return (
      <>
        <LoadError error={error} />
        <s-section>
          <EmptyState title="No templates to start from" action={<Link to="/app/agent/templates" className="sa-btn">Manage templates</Link>}>
            {error ? "The templates couldn't be loaded." : "Every template is switched off. Turn one on, or create your own."}
          </EmptyState>
        </s-section>
      </>
    );
  }

  return (
    <>
      <LoadError error={error} />
      {result && result.intent !== "preview" ? <ActionBanner result={result} /> : null}
      {result?.intent === "preview" && !result.ok ? <ActionBanner result={result} /> : null}
      {clone ? <CloneNote clone={clone} selected={selected} /> : null}
      <s-section heading="1. Pick a template">
        <p className="sa-muted" style={{ marginBottom: 10 }}>
          Each template is a ready-made task. You fill in the blanks; the agent does the legwork and reports back with its sources.{" "}
          <Link to="/app/agent/templates">Manage templates</Link>
        </p>
        <TemplatePicker templates={templates} selectedKey={selected?.key || ""} editId={cloneForForm?.mode === "edit" ? cloneForForm.id : undefined} />
      </s-section>
      {selected ? (
        <s-section heading={`2. Fill in the details — ${selected.name}`}>
          <TaskForm template={selected} result={result} clone={cloneForForm} />
        </s-section>
      ) : (
        <s-section>
          <p className="sa-muted">Choose a template above to fill in the details.</p>
        </s-section>
      )}
    </>
  );
}
