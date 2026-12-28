// Base direction belongs to the text, even when HA changes language after
// mounting the shell. Keep list markers with their text, explicit directions
// intact and the shell, grids and action rows in HA's direction.
const prose = ":is(h1,h2,h3,p,small,.notice > strong,.guide-topic-body ul,.guide-topic-body ol,ul.notice,.empty,td[colspan]):not([dir])";

export function setProseDirection(root) {
  for (const element of root?.querySelectorAll?.(prose) || []) element.dir = "auto";
}
