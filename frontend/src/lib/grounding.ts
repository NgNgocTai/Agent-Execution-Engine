/** What the server's answer check found, as sentences for the reader. Empty when there is nothing to warn about. */
export function groundingWarnings(report: unknown): string[] {
  if (!report || typeof report !== "object") return [];
  const { status, unknown_ids, unsupported_numbers } = report as Record<string, unknown>;
  const list = (value: unknown) => Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
  const warnings: string[] = [];
  const ids = list(unknown_ids);
  const numbers = list(unsupported_numbers);
  if (ids.length) warnings.push(`Mã bằng chứng không có trong lượt chạy này: ${ids.join(", ")}.`);
  if (numbers.length) warnings.push(`Không tìm thấy trong dữ liệu tool của lượt chạy này: ${numbers.join("; ")}. Hãy kiểm tra lại trước khi dùng.`);
  if (status === "uncited") warnings.push("Câu trả lời không dẫn mã bằng chứng nào từ kết quả tool.");
  return warnings;
}
