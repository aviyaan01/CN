/**
 * Lightweight standalone client-side image compression helper.
 * Extracted from rich_media.js so attachments.js never pulls in the full
 * canvas editor / sticker / GIF / poll bundle on initial chat load.
 */

export async function compressImageIfNeeded(file, isHd = false) {
  if (isHd || !file) return file;
  const mime = (file.type || "").toLowerCase();
  if (!mime.startsWith("image/") || mime === "image/gif" || mime === "image/svg+xml") return file;
  return new Promise((resolve) => {
    const img = new Image();
    const objUrl = URL.createObjectURL(file);
    img.onload = () => {
      try {
        const maxEdge = 1600;
        const scale = Math.min(1, maxEdge / Math.max(img.width || 1, img.height || 1));
        const w = Math.max(1, Math.round(img.width * scale));
        const h = Math.max(1, Math.round(img.height * scale));
        const canvas = document.createElement("canvas");
        canvas.width = w;
        canvas.height = h;
        canvas.getContext("2d").drawImage(img, 0, 0, w, h);
        canvas.toBlob(
          (blob) => {
            if (!blob || (scale === 1 && blob.size >= file.size)) {
              resolve(file);
              return;
            }
            const outName = file.name.replace(/\.(png|webp|jpeg|jpg)$/i, "") + ".jpg";
            resolve(new File([blob], outName, { type: "image/jpeg" }));
          },
          "image/jpeg",
          0.8
        );
      } catch {
        resolve(file);
      } finally {
        URL.revokeObjectURL(objUrl);
      }
    };
    img.onerror = () => {
      URL.revokeObjectURL(objUrl);
      resolve(file);
    };
    img.src = objUrl;
  });
}
