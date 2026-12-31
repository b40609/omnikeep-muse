// Blank installation: no experience-batch records or static cover assets.
const COVERS: Record<string, string> = {};
const COVER_POS: Record<string, string> = {};

export function coverFor(itemId: string, _sourceType: string, _tags: string[]): string | null {
  return COVERS[itemId] ?? null;
}
export function coverPosFor(itemId: string): string {
  return COVER_POS[itemId] ?? "50% 50%";
}
export const REAL_COVER_COUNT = Object.keys(COVERS).length;
