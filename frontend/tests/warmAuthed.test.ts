import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { AuthState } from '../src/lib/auth.ts';
import { FRESH_MS } from '../src/lib/cache.ts';
import { authedKey, putWarm, takeWarm } from '../src/lib/warmAuthed.ts';

const auth = (status: AuthState['status'], id?: number): AuthState =>
  ({ status, user: id ? ({ id } as AuthState['user']) : null, isAdmin: false, startParam: null });

test('ключ запроса со входом: свой у каждого пользователя, пока вход неизвестен — нет', () => {
  assert.equal(authedKey(auth('loading'), '/api/x'), null);
  assert.equal(authedKey(auth('anon'), '/api/x'), 'auth:anon:/api/x');
  assert.equal(authedKey(auth('user', 7), '/api/x'), 'auth:7:/api/x');
});

test('заранее отправленный запрос берётся один раз, только своим ключом и только свежим', async () => {
  putWarm('auth:7:/a', Promise.resolve(1), 1000);
  assert.equal(takeWarm('auth:anon:/a', 1000), null);
  assert.equal(await takeWarm('auth:7:/a', 1000 + FRESH_MS - 1), 1);
  assert.equal(takeWarm('auth:7:/a', 1000), null);
  putWarm('auth:7:/a', Promise.resolve(2), 1000);
  assert.equal(takeWarm('auth:7:/a', 1000 + FRESH_MS), null);
});
