/** Compare JSON values without treating object-key order as meaningful. */
export function jsonValueEquals(left: unknown, right: unknown): boolean {
  const activePairs = new WeakMap<object, WeakSet<object>>();

  function equals(leftValue: unknown, rightValue: unknown): boolean {
    if (Object.is(leftValue, rightValue)) {
      return true;
    }

    if (
      leftValue === null ||
      rightValue === null ||
      typeof leftValue !== "object" ||
      typeof rightValue !== "object"
    ) {
      return false;
    }

    if (Array.isArray(leftValue) || Array.isArray(rightValue)) {
      return (
        Array.isArray(leftValue) &&
        Array.isArray(rightValue) &&
        leftValue.length === rightValue.length &&
        leftValue.every((item, index) => equals(item, rightValue[index]))
      );
    }

    try {
      const leftPrototype = Object.getPrototypeOf(leftValue);
      const rightPrototype = Object.getPrototypeOf(rightValue);
      if (
        (leftPrototype !== Object.prototype && leftPrototype !== null) ||
        (rightPrototype !== Object.prototype && rightPrototype !== null)
      ) {
        return false;
      }

      let activeRightValues = activePairs.get(leftValue);
      if (activeRightValues?.has(rightValue)) {
        return false;
      }
      if (!activeRightValues) {
        activeRightValues = new WeakSet();
        activePairs.set(leftValue, activeRightValues);
      }
      activeRightValues.add(rightValue);

      try {
        const leftRecord = leftValue as Record<string, unknown>;
        const rightRecord = rightValue as Record<string, unknown>;
        const leftKeys = Object.keys(leftRecord);
        const rightKeys = Object.keys(rightRecord);

        return (
          leftKeys.length === rightKeys.length &&
          leftKeys.every(
            (key) =>
              Object.prototype.hasOwnProperty.call(rightRecord, key) &&
              equals(leftRecord[key], rightRecord[key]),
          )
        );
      } finally {
        activeRightValues.delete(rightValue);
      }
    } catch {
      return false;
    }
  }

  try {
    return equals(left, right);
  } catch {
    return false;
  }
}
