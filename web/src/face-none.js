// "@halo/face" in the open copy, which has no character art or face code: the dashboard shows no face
// and speaks nothing. The full tree points "@halo/face" at ./face/index.js.
export const available = false;
export const Avatar = null;
export const FullBodyAvatar = null;
export const SpeechPlayer = null;
export function sentenceFace() {
  return { emotion: "neutral", expression: "idle", question: false };
}
export function saidLength() {
  return 0;
}
