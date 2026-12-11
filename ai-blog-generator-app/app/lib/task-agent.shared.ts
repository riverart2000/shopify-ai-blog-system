/** Helpers shared by Task Agent loaders and components (safe in the browser). */

/** Encode one URL path segment (ids come from the browser). */
export function seg(value: string | number): string {
  return encodeURIComponent(String(value ?? ""));
}

/** A tick-box field's saved value ("a,b", or one per line from a copied task) → the ticked values. */
export function tickedValues(value: string): string[] {
  return value.split(/[,\n]/).map((item) => item.trim()).filter(Boolean);
}

/** A post's numbers, e.g. "12 likes, 3 comments". The Social Engine gives one row of numbers per place the post went to. */
export function metricNumbers(metrics: unknown): string {
  const totals = new Map<string, number>();
  for (const row of Array.isArray(metrics) ? metrics : [metrics]) {
    if (!row || typeof row !== "object") continue;
    for (const [name, value] of Object.entries(row)) {
      if (typeof value === "number" && value > 0) totals.set(name, (totals.get(name) || 0) + value);
    }
  }
  return [...totals].map(([name, value]) => `${value} ${name.replace(/_/g, " ")}`).join(", ");
}
