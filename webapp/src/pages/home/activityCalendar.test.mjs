import assert from 'node:assert/strict';
import { buildActivityCalendar, getIsoWeek } from './activityCalendar.ts';
import test from 'node:test';

test('places days on Monday-based weeks and leaves future days blank', () => {
    const weeks = buildActivityCalendar([{ activityDate: '2024-01-01', amount: 3 }], '2024', '2024-01-02');
    assert.equal(weeks[0][0].count, 3);
    assert.deepEqual(weeks[0][1].dates, ['2024-01-02']);
    assert.deepEqual(weeks[0][2].dates, []);
    assert.equal(weeks.length, 53);
});

test('sums ISO weeks across calendar year boundaries', () => {
    const weeks = buildActivityCalendar([
        { activityDate: '2019-12-30', amount: 2 },
        { activityDate: '2021-01-04', amount: 3 },
        { activityDate: '2021-01-01', amount: 5 },
        { activityDate: '2024-12-30', amount: 6 },
        { activityDate: '2024-02-29', amount: 4 },
    ], undefined, '2024-12-31');
    assert.equal(weeks.length, 53);
    assert.equal(weeks[0][0].count, 11);
    assert.deepEqual(weeks[0][0].dates, ['2019-12-30', '2021-01-04', '2024-01-01', '2024-12-30']);
    assert.equal(weeks[52][4].count, 5);
    assert.equal(weeks[8][3].count, 4);
});

test('identifies ISO week-years at both ends of a calendar year', () => {
    assert.deepEqual(getIsoWeek('2021-01-01'), { year: 2020, week: 53 });
    assert.deepEqual(getIsoWeek('2021-01-04'), { year: 2021, week: 1 });
    assert.deepEqual(getIsoWeek('2024-12-30'), { year: 2025, week: 1 });
    assert.deepEqual(getIsoWeek('2023-01-01'), { year: 2022, week: 52 });
});

test('supports leap years that span 54 Monday-based weeks', () => {
    const weeks = buildActivityCalendar([{ activityDate: '2012-12-31', amount: 1 }], '2012', '2012-12-31');
    assert.equal(weeks.length, 54);
    assert.equal(weeks[53][0].count, 1);
    assert.deepEqual(weeks[53][1].dates, []);
});
