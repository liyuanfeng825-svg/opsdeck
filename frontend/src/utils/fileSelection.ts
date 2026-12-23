export interface FileSelectionModifiers {
  toggle: boolean;
  range: boolean;
}

export interface FileSelectionResult {
  selected: Set<string>;
  anchor: string | null;
}

export function updateFileSelection(
  current: Set<string>,
  orderedNames: string[],
  target: string,
  anchor: string | null,
  modifiers: FileSelectionModifiers,
): FileSelectionResult {
  const targetIndex = orderedNames.indexOf(target);
  const anchorIndex = anchor === null ? -1 : orderedNames.indexOf(anchor);
  if (
    modifiers.range &&
    anchor !== null &&
    anchorIndex >= 0 &&
    targetIndex >= 0
  ) {
    const selected = modifiers.toggle
      ? new Set(current)
      : new Set<string>();
    const start = Math.min(anchorIndex, targetIndex);
    const end = Math.max(anchorIndex, targetIndex);
    for (let index = start; index <= end; index += 1) {
      selected.add(orderedNames[index]);
    }
    return { selected, anchor };
  }
  if (modifiers.toggle) {
    const selected = new Set(current);
    if (selected.has(target)) {
      selected.delete(target);
    } else {
      selected.add(target);
    }
    return { selected, anchor: target };
  }
  return {
    selected: new Set([target]),
    anchor: target,
  };
}

export function selectAllFileEntries(orderedNames: string[]): Set<string> {
  return new Set(orderedNames);
}
