export function characterCount(count) {
  return count.toLocaleString() + (count === 1 ? " character" : " characters");
}
