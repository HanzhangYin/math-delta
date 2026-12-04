import assert from 'node:assert/strict';
import test from 'node:test';
import { fromCheck } from '../pi-readonly.mjs';

test('accept only a ready Codex subscription; never accept a key or other provider', () => {
  const ready = {status:'ready',provider:'openai-codex',authType:'oauth',credentials:'fixture'};
  const parsed = x => fromCheck(JSON.stringify({...ready,...x}));
  assert.equal(parsed({}).source, 'OAuth');
  for (const x of [{provider:'openai'},{authType:'api_key'},{status:'not_ready'},{credentials:null}]) {
    assert.equal(parsed(x),undefined);
  }
});
