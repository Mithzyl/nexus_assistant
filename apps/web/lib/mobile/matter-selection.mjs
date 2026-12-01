/** Apply once per selected matter and retain failures for review after refreshing the list. */
export async function applyMatterSelection(matters, apply) {
  const failedIds = [];
  let succeeded = 0;
  for (const matter of matters) {
    try {
      await apply(matter);
      succeeded++;
    } catch {
      failedIds.push(matter.matter_id);
    }
  }
  return {succeeded, failedIds};
}

/** Toggle only this group's currently loaded checkboxes, preserving selections in other groups. */
export function toggleLoadedMatterGroup(selectedIds, rows) {
  const selected = new Set(selectedIds);
  const allSelected = rows.every(row => selected.has(row.matter_id));
  for (const row of rows) {
    if (allSelected) selected.delete(row.matter_id);
    else selected.add(row.matter_id);
  }
  return [...selected];
}
