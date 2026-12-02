import assert from 'node:assert/strict';
import { buildActivityCalendar } from './activityCalendar.ts';
import test from 'node:test';

test('places days on Monday-based weeks and leaves future days blank', () => {
    const weeks = buildActivityCalendar([{ activityDate: '2024-01-01', amount: 3 }], '2024', '2024-01-02');
    assert.equal(weeks[0][0].count, 3);
    assert.deepEqual(weeks[0][1].dates, ['2024-01-02']);
    assert.deepEqual(weeks[0][2].dates, []);
    assert.equal(weeks.length, 53);
});

test('sums aligned week and weekday cells across years', () => {
    const weeks = buildActivityCalendar([
        { activityDate: '2023-01-01', amount: 2 },
        { activityDate: '2024-01-07', amount: 3 },
        { activityDate: '2024-02-29', amount: 4 },
    ], undefined, '2024-12-31');
    assert.equal(weeks[0][6].count, 5);
    assert.deepEqual(weeks[0][6].dates, ['2023-01-01', '2024-01-07']);
    assert.equal(weeks[8][3].count, 4);
});

test('supports leap years that span 54 Monday-based weeks', () => {
    const weeks = buildActivityCalendar([{ activityDate: '2012-12-31', amount: 1 }], '2012', '2012-12-31');
    assert.equal(weeks.length, 54);
    assert.equal(weeks[53][0].count, 1);
    assert.deepEqual(weeks[53][1].dates, []);
});
