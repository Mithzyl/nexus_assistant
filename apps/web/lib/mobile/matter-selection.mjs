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
