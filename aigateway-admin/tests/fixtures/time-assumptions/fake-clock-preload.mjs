// 测试预加载：把全局时钟固定到 FAKE_NOW_MS，用于验证检查器不读取真实时钟。
const fixed = Number(process.env.FAKE_NOW_MS ?? "0");
const RealDate = Date;

class FixedDate extends RealDate {
  constructor(...args) {
    if (args.length === 0) {
      super(fixed);
    } else {
      super(...args);
    }
  }

  static now() {
    return fixed;
  }
}

globalThis.Date = FixedDate;
