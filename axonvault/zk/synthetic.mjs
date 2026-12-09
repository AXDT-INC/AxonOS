import { createHash, getDiffieHellman, randomBytes } from 'node:crypto';

// Development-only OR proof of equal discrete logs. The fabricated fixture
// secrets are public so anyone can run the example independently of an issuer.
const VERSION = 'axonlife/synthetic-or-dleq/v1';
export const SYNTHETIC_CAMPAIGN = 'synthetic-wellness-v1';
export const SYNTHETIC_PERIOD = '2026-12';
const GROUP = getDiffieHellman('modp14');
const WIDTH = GROUP.getPrime().length;
const fromBytes = bytes => BigInt('0x' + bytes.toString('hex'));
const P = fromBytes(GROUP.getPrime());
const G = fromBytes(GROUP.getGenerator());
const Q = (P - 1n) / 2n;
const encode = value => value.toString(16).padStart(WIDTH * 2, '0');
const scalarEncoding = new RegExp('^[0-9a-f]{' + (WIDTH * 2) + '}$');
const fixtureRows = [
  { id: 'fixture-a', days: 6 },
  { id: 'fixture-b', days: 5 },
  { id: 'fixture-c', days: 7 },
  { id: 'fixture-d', days: 2 },
];

function power(base, exponent) {
  let result = 1n;
  while (exponent > 0n) {
    if (exponent & 1n) result = result * base % P;
    base = base * base % P;
    exponent >>= 1n;
  }
  return result;
}

// All inputs are arrays of strings or arrays; JSON length/escaping preserves
// field boundaries. The version string domain-separates all hash purposes.
function hash(label, fields) {
  return createHash('sha512').update(JSON.stringify([VERSION, label, ...fields])).digest();
}

function demoSecret(id) {
  return fromBytes(hash('public-fixture-secret', [id])) + 1n;
}

const roster = fixtureRows.filter(row => row.days >= 5).map(({ id }) => ({
  id, publicKey: power(G, demoSecret(id)),
}));
const publicKeys = roster.map(entry => encode(entry.publicKey));

function context(fields) {
  const { campaign = SYNTHETIC_CAMPAIGN, period = SYNTHETIC_PERIOD, challenge } = fields;
  if (campaign !== SYNTHETIC_CAMPAIGN ||
      typeof period !== 'string' || !/^[0-9]{4}-(0[1-9]|1[0-2])$/.test(period) ||
      typeof challenge !== 'string' || !/^[A-Za-z0-9_-]{22,86}$/.test(challenge)) {
    throw new Error('Invalid synthetic campaign, period, or challenge');
  }
  return { campaign, period, challenge };
}

// Hash to a square in the subgroup, without publishing a discrete log with
// respect to G. Deriving H as G^hash(scope) would reveal the selected member.
function scopedBase({ campaign, period }) {
  for (let counter = 0; ; counter++) {
    const input = JSON.stringify([VERSION, 'nullifier-base', campaign, period, counter]);
    const candidate = fromBytes(createHash('shake256', { outputLength: WIDTH + 32 })
      .update(input).digest()) % P;
    const square = candidate * candidate % P;
    if (square > 1n) return square;
  }
}

function randomScalar() {
  for (;;) {
    const value = fromBytes(randomBytes(WIDTH));
    if (value > 0n && value < Q) return value;
  }
}

function transcript({ campaign, period, challenge }, base, nullifier, commitments) {
  return fromBytes(hash('proof-challenge', [
    campaign, period, challenge, publicKeys, encode(base), encode(nullifier),
    commitments.map(([a, b]) => [encode(a), encode(b)]),
  ])) % Q;
}

// For each branch verify G^s Y^c = A and H^s N^c = B. Deriving A,B from
// responses lets the verifier independently reconstruct the Fiat-Shamir input.
function commitmentsFor(publicKey, base, nullifier, c, s) {
  return [
    power(G, s) * power(publicKey, c) % P,
    power(base, s) * power(nullifier, c) % P,
  ];
}

export function createSyntheticProof({ memberId = 'fixture-a', ...fields }) {
  const ctx = context(fields);
  const index = roster.findIndex(member => member.id === memberId);
  if (index === -1) throw new Error('Fixture is ineligible');
  const secret = demoSecret(memberId);
  const base = scopedBase(ctx);
  const nullifier = power(base, secret);
  const nonce = randomScalar();
  const branches = [];
  const commitments = [];
  let simulatedSum = 0n;
  for (const [i, member] of roster.entries()) {
    if (i === index) {
      commitments.push([power(G, nonce), power(base, nonce)]);
      branches.push(null);
    } else {
      const c = randomScalar();
      const s = randomScalar();
      simulatedSum = (simulatedSum + c) % Q;
      commitments.push(commitmentsFor(member.publicKey, base, nullifier, c, s));
      branches.push([encode(c), encode(s)]);
    }
  }
  const c = (transcript(ctx, base, nullifier, commitments) - simulatedSum + Q) % Q;
  const response = (nonce - (c * secret % Q) + Q) % Q;
  branches[index] = [encode(c), encode(response)];
  return { version: VERSION, nullifier: encode(nullifier), branches };
}

function decode(value) {
  if (typeof value !== 'string' || value.length !== WIDTH * 2 || !scalarEncoding.test(value)) {
    throw new Error('Non-canonical proof value');
  }
  return BigInt('0x' + value);
}

export function verifySyntheticProof(proof, fields) {
  try {
    const ctx = context(fields);
    if (!proof || Object.keys(proof).sort().join(',') !== 'branches,nullifier,version' ||
        proof.version !== VERSION || !Array.isArray(proof.branches) ||
        proof.branches.length !== roster.length) return false;
    const nullifier = decode(proof.nullifier);
    if (nullifier <= 1n || nullifier >= P - 1n || power(nullifier, Q) !== 1n) return false;
    const base = scopedBase(ctx);
    let sum = 0n;
    const commitments = proof.branches.map((branch, index) => {
      if (!Array.isArray(branch) || branch.length !== 2) throw new Error('Invalid branch');
      const [c, s] = branch.map(decode);
      if (c >= Q || s >= Q) throw new Error('Non-canonical scalar');
      sum = (sum + c) % Q;
      return commitmentsFor(roster[index].publicKey, base, nullifier, c, s);
    });
    return sum === transcript(ctx, base, nullifier, commitments);
  } catch {
    return false;
  }
}
