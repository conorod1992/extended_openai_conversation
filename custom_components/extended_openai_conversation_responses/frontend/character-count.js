// Match Python len() without allocating an array for a large editor draft.
export function codePointLength(value) {
  let length = value.length;
  for (let index = 0; index < value.length; index++) {
    if (value.codePointAt(index) > 0xFFFF) {
      length--;
      index++;
    }
  }
  return length;
}

export function characterCount(count) {
  return count.toLocaleString() + (count === 1 ? " character" : " characters");
}
