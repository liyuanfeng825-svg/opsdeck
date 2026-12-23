export function validateEntryName(name: string, label = "名称"): string {
  const value = name.trim();
  if (!value) {
    return `${label}不能为空`;
  }
  if (value === "." || value === "..") {
    return `${label}无效`;
  }
  if (/[\\/]/.test(value) || value.includes("\0")) {
    return `${label}不能包含路径分隔符`;
  }
  return "";
}

export function validateAbsolutePath(
  path: string,
  label = "目标目录",
): string {
  const value = path.trim();
  if (!value.startsWith("/")) {
    return `${label}必须是以 / 开头的绝对路径`;
  }
  if (value.split("/").includes("..") || value.includes("\0")) {
    return `${label}路径无效`;
  }
  return "";
}
