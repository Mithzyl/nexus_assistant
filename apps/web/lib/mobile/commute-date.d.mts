export function commuteAdviceMode(day: {service_date:string; status:string; arrival_local_time:string} | null, today:string, clock:string, plan?: {enabled:boolean; matter_id?:string|null; weekdays:number[]; effective_from?:string|null}|null): "today" | "past" | "selected" | "loading";
export function linkedCommuteDate(values:string[], defaultDate:()=>string): string;
