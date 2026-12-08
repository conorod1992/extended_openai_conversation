import fs from "node:fs";
import path from "node:path";

export default class BenchmarkReporter {
  onBegin(_, suite) {
    this.tests = suite.allTests();
  }

  onEnd() {
    const rows = this.tests.map(test => ({
      file: path.relative(process.cwd(), test.location.file).split(path.sep).join("/"),
      title: test.titlePath().slice(3),
      outcome: test.outcome(),
      duration: test.results.reduce((total, result) => total + result.duration, 0),
    }));
    fs.writeFileSync(process.env.EOAI_BROWSER_TIMINGS, JSON.stringify(rows));
  }
}
