const { test } = require('node:test');
const assert = require('node:assert/strict');
const { appendDictation, chatPayload, needsSubscription } = require('../src/lib/bobChat.ts');

test('the composer locks only after the third free reply and unlocks on purchase', () => {
  for (const left of [3, 2, 1, 0]) {
    assert.equal(needsSubscription({ subscribed: false, freeChatsRemaining: left }), left === 0);
  }
  assert.equal(needsSubscription({ subscribed: true, freeChatsRemaining: 0 }), false);
  assert.equal(needsSubscription(null), false);
});
test('on-device transcription builds an editable draft without sending audio', () => {
  assert.equal(appendDictation('I want ', ' a gin sour '), 'I want a gin sour');
  assert.equal(appendDictation('', '  来一杯  '), '来一杯');
  assert.equal(appendDictation('draft', ''), 'draft');
});
test('cabinet contents are shared only when selected', () => {
  const draft = { text: ' Hello ', inventory: ['gin'], useCabinet: false };
  assert.deepEqual(chatPayload(draft), { user_message: 'Hello', inventory: [], use_inventory: false });
  assert.deepEqual(chatPayload({ ...draft, useCabinet: true }).inventory, ['gin']);
});
