/** Select one valid service date from a notification link, or use the plan's normal default. */
export function linkedCommuteDate(values, defaultDate) {
  const value = values.length === 1 ? values[0] : "";
  if (/^(?!0000)\d{4}-\d{2}-\d{2}$/.test(value)) {
    const date = new Date(value + "T00:00:00Z");
    if (Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value) return value;
  }
  return defaultDate();
}

/** Today's manual check handles only a still-upcoming arrival; other dates use their dated route. */
export function commuteAdviceMode(day, today, clock, plan) {
  if (!day) return "loading";
  const standalone = plan?.enabled && !plan.matter_id && day.status === "inactive";
  const weekday = new Date(day.service_date + "T12:00:00Z").getUTCDay() || 7;
  const legacyServiceDay = standalone && plan.weekdays.includes(weekday)
    && (!plan.effective_from || day.service_date >= plan.effective_from);
  if (day.status !== "upcoming" && day.status !== "past" && !legacyServiceDay) return "selected";
  if (day.status === "past" || day.service_date < today ||
    (day.service_date === today && clock >= day.arrival_local_time)) return "past";
  return day.service_date === today ? "today" : "selected";
}
