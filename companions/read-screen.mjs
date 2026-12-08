import { Terminal } from "./port.mjs";

const term = new Terminal(2, 8);
const bytes = new TextEncoder().encode("\x1b[1m界A\x1b[0m\x1b[6n");
term.feed(bytes.subarray(0, 5));
term.feed(bytes.subarray(5));

const result = term.result(3);
console.log(result.lines[0]);
console.log(`widths ${result.widths.join(", ")}`);
console.log(`reply ${result.reply_hex}`);
