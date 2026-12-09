// MIT. Incremental terminal subset independent of the Python package.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

export class Terminal {
  constructor(rows, cols) {
    if (!(rows > 0 && cols > 0)) throw new RangeError("positive geometry required");
    this.rows = rows;
    this.cols = cols;
    this.grid = Array.from({ length: rows }, () => this.blank());
    this.row = this.col = 0;
    this.bold = this.wrap = false;
    this.state = "ground";
    this.params = "";
    this.anchor = null;
    this.decoder = new TextDecoder("utf-8", { ignoreBOM: true });
    this.replies = [];
  }

  blank() {
    return Array.from({ length: this.cols }, () => this.blankCell());
  }

  blankCell(bold = false, written = false) {
    return { text: " ", width: 1, role: "normal", bold, written };
  }

  linefeed() {
    if (++this.row === this.rows) {
      this.grid.shift(); this.grid.push(this.blank()); this.row--;
    }
    this.wrap = false;
    this.anchor = null;
  }

  clearPreviousSpacer() {
    const previous = this.grid[this.row - 1];
    if (previous?.at(-1).role === "spacer") previous[this.cols - 1] = this.blankCell();
  }

  clearWrappedHead() {
    const next = this.grid[this.row + 1];
    if (this.grid[this.row].at(-1).role === "spacer" && next?.[0].role === "wide") {
      next[0] = this.blankCell();
      next[1] = this.blankCell();
    }
  }

  print(text) {
    for (let ch of text) {
      const cp = ch.codePointAt(0);
      if (cp >= 0x0300 && cp <= 0x036f) {
        if (this.anchor) this.anchor.text += ch;
        continue;
      }
      let width = /\p{Unified_Ideograph}/u.test(ch) ? 2 : 1;
      if (width > this.cols) {
        ch = "�";
        width = 1;
      }
      let madeSpacer = false;
      if (this.wrap || this.col + width > this.cols) {
        if (!this.wrap && width === 2) {
          madeSpacer = true;
          this.grid[this.row][this.col] = {
            text: "", width: 0, role: "spacer", bold: false, written: true,
          };
        }
        this.col = 0;
        this.linefeed();
      }
      const row = this.grid[this.row];
      const first = row[this.col];
      if (!madeSpacer && ((this.col === 0 && first.role === "wide") ||
                          (this.col === 1 && first.role === "continuation"))) {
        this.clearPreviousSpacer();
      }
      if (this.col + width === this.cols) this.clearWrappedHead();
      if (first.role === "continuation") {
        row[this.col - 1] = this.blankCell(row[this.col - 1].bold, true);
      }
      if (row[this.col + width]?.role === "continuation") {
        row[this.col + width] = this.blankCell(row[this.col + width].bold);
      }
      this.anchor = {
        text: ch, width, role: width === 2 ? "wide" : "normal", bold: this.bold, written: true,
      };
      row[this.col] = this.anchor;
      if (width === 2) {
        row[this.col + 1] = {
          text: "", width: 0, role: "continuation", bold: this.bold, written: true,
        };
      }
      this.col += width;
      this.wrap = this.col === this.cols;
      if (this.wrap) this.col--;
    }
  }

  eraseLine(mode) {
    if (![0, 1, 2].includes(mode)) return;
    const row = this.grid[this.row];
    let start = mode === 0 ? this.col : 0;
    let end = mode === 1 ? this.col + 1 : this.cols;
    if (row[start].role === "continuation") start--;
    if (row[end]?.role === "continuation") end++;
    if (start === 0) this.clearPreviousSpacer();
    if (end === this.cols) this.clearWrappedHead();
    for (let col = start; col < end; col++) row[col] = this.blankCell();
    this.anchor = null;
    this.wrap = false;
  }

  feed(bytes) {
    for (const b of bytes) {
      if (b === 27) { this.print(this.decoder.decode()); this.state = "esc"; continue; }
      if (this.state === "esc") {
        this.state = b === 91 ? "csi" : "ground"; this.params = ""; continue;
      }
      if (this.state === "csi") {
        if (b < 64) {
          if (this.params.length >= 64) throw new RangeError("CSI parameter budget");
          this.params += String.fromCharCode(b); continue;
        }
        const args = this.params.split(";").map(Number);
        if (b === 109) {
          for (const arg of args) { if (arg === 1) this.bold = true; if (arg === 0 || arg === 22) this.bold = false; }
        } else if (b === 110 && args[0] === 6) {
          this.replies.push(Buffer.from("\x1b[" + (this.row + 1) + ";" + (this.col + 1) + "R"));
        } else if (b === 75) {
          this.eraseLine(args[0] || 0);
        } else if (b === 72 || b === 102) {
          this.anchor = null;
          this.row = Math.min(this.rows - 1, Math.max(0, (args[0] || 1) - 1));
          this.col = Math.min(this.cols - 1, Math.max(0, (args[1] || 1) - 1)); this.wrap = false;
        }
        this.state = "ground"; continue;
      }
      if (b === 13) { this.print(this.decoder.decode()); this.col = 0; this.wrap = false; this.anchor = null; }
      else if (b === 10) { this.print(this.decoder.decode()); this.linefeed(); }
      else if (b >= 32 && b !== 127) this.print(this.decoder.decode(Uint8Array.of(b), { stream: true }));
    }
  }

  result(widthCount) {
    return {
      lines: this.grid.map(row => row.slice(0, row.findLastIndex(c => c.written) + 1).map(c => c.text).join("")),
      widths: this.grid[0].slice(0,widthCount).map(c => c.width), cursor: [this.row,this.col],
      bold_columns: this.grid[0].flatMap((c,i) => c.width && c.bold ? [i] : []),
      reply_hex: Buffer.concat(this.replies).toString("hex"),
    };
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const item = JSON.parse(readFileSync(process.argv[2], "utf8"));
  const term = new Terminal(item.size.rows,item.size.cols);
  for (const chunk of item.input_hex) term.feed(Buffer.from(chunk,"hex"));
  const output = term.result(item.expect.widths.length);
  assert.deepEqual(output,item.expect);
  console.log(JSON.stringify(output));
}
