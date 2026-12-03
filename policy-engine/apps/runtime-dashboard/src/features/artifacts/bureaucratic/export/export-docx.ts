import type { z } from "zod";
import type { bureaucraticEditableDocxSchema } from "@/api/validators";

type EditableDocx = z.infer<typeof bureaucraticEditableDocxSchema>;

/** Verify the exact Runtime response bytes before handing them to the browser. */
export async function decodeBureaucraticDocx(file: EditableDocx) {
  const bytes = Uint8Array.from(atob(file.content_base64), (char) =>
    char.charCodeAt(0),
  );
  if (
    bytes.length !== file.byte_size ||
    bytes[0] !== 0x50 ||
    bytes[1] !== 0x4b ||
    bytes[2] !== 0x03 ||
    bytes[3] !== 0x04
  ) {
    throw new Error("Editable draft bytes do not match the OOXML receipt");
  }
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  const hex = [...new Uint8Array(digest)]
    .map((byte) => byte.toString(16).padStart(2, "0"))
    .join("");
  if (`sha256:${hex}` !== file.content_sha256) {
    throw new Error("Editable draft bytes do not match the content digest");
  }
  return bytes;
}
