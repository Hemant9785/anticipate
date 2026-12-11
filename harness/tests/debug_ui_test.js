'use strict';
const assert = require('node:assert/strict');
class Element {
  constructor(tag) { this.tagName = tag; this.children = []; this.value = ''; }
  set textContent(value) { this.value = String(value); this.children = []; }
  get textContent() { return this.value + this.children.map(c => c.textContent).join(''); }
  set innerHTML(_) { throw Error('Recorded values must never enter innerHTML'); }
  append(...children) { this.children.push(...children); }
}
global.document = {createElement: tag => new Element(tag), createTextNode: text => ({textContent:text})};
const {node, highlight} = require('../ui/debug.js');
const hostile = '<img src=x onerror="global.pwned=true"><script>alert(1)</script> https://evil.example';
const output = node('pre', hostile);
assert.equal(output.textContent, hostile);
assert.equal(output.children.length, 0);
const prompt = node('pre');
highlight(prompt, 'system: ' + hostile + ' done', [hostile, '<script>']);
assert.equal(prompt.textContent, 'system: ' + hostile + ' done');
assert.equal(prompt.children.filter(c => c.tagName === 'mark').length, 1);
assert(!prompt.children.some(c => ['a','img','script'].includes(c.tagName)));
assert.equal(global.pwned, undefined);
