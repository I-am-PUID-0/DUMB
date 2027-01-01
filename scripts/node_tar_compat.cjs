'use strict';

// The CommonJS callers shipped in npm 12 and pnpm 10 expect tar 7's
// streams. Keep tar 8 in charge of parsing, path checks and file writes.
const { EventEmitter } = require('node:events');
const { readFile } = require('node:fs/promises');
const { Duplex, Readable } = require('node:stream');
const { buffer } = require('node:stream/consumers');
const tar = require('./dist/commonjs/index.min.js');

function create(options, files) {
  const { onWriteEntry } = options;
  if (onWriteEntry) {
    // pacote redirects package.json to a copy without patchedDependencies.
    // tar 8 has already read the original body before this hook runs.
    options = { ...options, async onWriteEntry(entry) {
      const file = {
        path: entry.path.replace(/^\.\//, ''),
        absolute: entry.absolute,
        stat: { size: entry.size, nlink: entry.nlink },
      };
      await onWriteEntry(file);
      if (file.absolute !== entry.absolute) {
        if (file.path !== 'package.json') throw new Error('Unexpected npm entry rewrite');
        const body = await readFile(file.absolute);
        if (body.length !== file.stat.size) throw new Error('npm manifest length changed');
        entry.type = 'File';
        entry.linkpath = undefined;
        entry.size = body.length;
        entry.body = body;
      }
    } };
  }
  const stream = Readable.fromWeb(tar.create(options, files));
  stream.concat = () => buffer(stream);
  return stream;
}

// npm and libnpmdiff pass the complete archive to end() and inspect
// metadata immediately. v8's parser filter fires before a body is ready.
function list({ onentry, filter, ...options }) {
  const sink = new EventEmitter();
  sink.end = input => {
    try {
      tar.listSync({ ...options, input, onEntry(entry) {
        const view = Object.assign(new EventEmitter(), {
          path: entry.path, size: entry.size, mode: entry.mode, type: entry.type,
          concat: () => Promise.resolve(Buffer.from(entry.arrayBuffer())),
          resume() {},
        });
        if (filter && !filter(entry.path, view)) return;
        onentry?.(view);
        if (view.listenerCount('data')) {
          for (const chunk of entry.body) view.emit('data', Buffer.from(chunk));
        }
        view.emit('end');
      } });
    } catch (error) {
      sink.emit('error', error);
    }
  };
  return sink;
}

function extract(options) {
  if (options.file || options.input) return tar.extract(options);
  // Node's async sink propagates backpressure and rejects the pipeline if
  // extraction fails. pacote also waits for 'end' rather than 'finish'.
  const sink = Duplex.from(async input => {
    // tar can finish at the end-of-archive marker before the HTTP stream
    // closes. Do not let the reader cancel the producer: Node treats a
    // partially consumed Duplex input as an abort. Drain transport padding
    // only after successful extraction, keeping upstream integrity checks.
    const archive = { [Symbol.asyncIterator]: () => ({ next: () => input.next() }) };
    await tar.extract({ ...options, input: archive });
    while (!(await input.next()).done) { /* consume to EOF */ }
  });
  sink.once('finish', () => sink.emit('end'));
  return sink;
}

module.exports = { ...tar, c: create, t: list, list, x: extract, extract };
