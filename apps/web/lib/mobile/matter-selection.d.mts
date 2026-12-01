export function applyMatterSelection<T extends {matter_id: string}>(matters: T[], apply: (matter:T)=>Promise<unknown>): Promise<{succeeded:number; failedIds:string[]}>;
export function toggleLoadedMatterGroup(selectedIds: string[], rows: {matter_id: string}[]): string[];
