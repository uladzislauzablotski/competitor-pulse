import { API, resetDatabase, resetLlm, resetSource } from "./helpers";

export default async function globalSetup(): Promise<void> {
  const health = await fetch(`${API}/api/health`).catch(() => null);
  if (!health?.ok) {
    throw new Error(`The stack is not running (${API}/api/health). Start it with \`make up\` first.`);
  }
  resetDatabase();
  await resetSource();
  await resetLlm();
}
