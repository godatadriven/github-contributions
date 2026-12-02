export interface DailyPullRequests {
    activityDate: string;
    amount: number;
}

export interface ActivityCell {
    count: number;
    dates: string[];
}

const DAY_MS = 24 * 60 * 60 * 1000;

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
        const weekCount = Math.floor(((end - start) / DAY_MS + startDay) / 7) + 1;
        while (weeks.length < weekCount) {
            weeks.push(Array.from({ length: 7 }, () => ({ count: 0, dates: [] })));
        }

        for (let time = start; time <= end; time += DAY_MS) {
            const date = new Date(time).toISOString().slice(0, 10);
            if (date > today) {
                break;
            }
            const offset = (time - start) / DAY_MS + startDay;
            const cell = weeks[Math.floor(offset / 7)][offset % 7];
            cell.dates.push(date);
            cell.count += counts.get(date) ?? 0;
        }
    }

    return weeks;
}
