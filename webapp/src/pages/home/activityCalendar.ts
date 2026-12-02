export interface DailyPullRequests {
    activityDate: string;
    amount: number;
}

export interface ActivityCell {
    count: number;
    dates: string[];
}

const DAY_MS = 24 * 60 * 60 * 1000;

export function getIsoWeek(date: string): { year: number; week: number } {
    const time = Date.parse(`${date}T00:00:00Z`);
    const weekday = (new Date(time).getUTCDay() + 6) % 7;
    const thursday = time + (3 - weekday) * DAY_MS;
    const year = new Date(thursday).getUTCFullYear();
    const january4 = Date.UTC(year, 0, 4);
    const firstMonday = january4 - ((new Date(january4).getUTCDay() + 6) % 7) * DAY_MS;
    return { year, week: Math.floor((time - weekday * DAY_MS - firstMonday) / (7 * DAY_MS)) + 1 };
}

export function buildActivityCalendar(
    rows: DailyPullRequests[],
    selectedYear: string | undefined,
    today: string,
): ActivityCell[][] {
    const years = selectedYear
        ? [Number(selectedYear)]
        : [...new Set(rows.map(row => Number(row.activityDate.slice(0, 4))))];
    const counts = new Map(rows.map(row => [row.activityDate, row.amount]));
    const weeks: ActivityCell[][] = [];

    for (const year of years) {
        const start = Date.UTC(year, 0, 1);
        const end = Date.UTC(year, 11, 31);
        const startDay = (new Date(start).getUTCDay() + 6) % 7;
        const weekCount = selectedYear ? Math.floor(((end - start) / DAY_MS + startDay) / 7) + 1 : 53;
        while (weeks.length < weekCount) {
            weeks.push(Array.from({ length: 7 }, () => ({ count: 0, dates: [] })));
        }

        for (let time = start; time <= end; time += DAY_MS) {
            const date = new Date(time).toISOString().slice(0, 10);
            if (date > today) {
                break;
            }
            const offset = (time - start) / DAY_MS + startDay;
            const weekIndex = selectedYear ? Math.floor(offset / 7) : getIsoWeek(date).week - 1;
            const cell = weeks[weekIndex][offset % 7];
            cell.dates.push(date);
            cell.count += counts.get(date) ?? 0;
        }
    }

    return weeks;
}
