import { Box, Typography, useTheme } from '@mui/material';
import { DailyPullRequests, buildActivityCalendar, getIsoWeek } from './activityCalendar.ts';
import { useMemo } from 'react';

const DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
const MONTH_NAMES = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const LIGHT_COLORS = ['#ebedf0', '#9be9a8', '#40c463', '#30a14e', '#216e39'];
const DARK_COLORS = ['#2d333b', '#0e4429', '#006d32', '#26a641', '#39d353'];

interface ActivityCalendarProps {
    data: DailyPullRequests[];
    selectedYear?: string;
}

function ActivityCalendar({ data, selectedYear }: ActivityCalendarProps) {
    const theme = useTheme();
    const today = new Date().toISOString().slice(0, 10);
    const weeks = useMemo(
        () => buildActivityCalendar(data, selectedYear, today),
        [data, selectedYear, today],
    );
    const colors = theme.palette.mode === 'dark' ? DARK_COLORS : LIGHT_COLORS;
    const maxCount = Math.max(0, ...weeks.flatMap(week => week.map(cell => cell.count)));
    const startDay = selectedYear ? (new Date(Date.UTC(Number(selectedYear), 0, 1)).getUTCDay() + 6) % 7 : 0;
    const monthLabels = selectedYear
        ? MONTH_NAMES.map((name, month) => ({
            name,
            week: Math.floor(((Date.UTC(Number(selectedYear), month, 1) - Date.UTC(Number(selectedYear), 0, 1)) / 86400000 + startDay) / 7),
        }))
        : [];

    if (!selectedYear && weeks.length === 0) {
        return <Typography color="text.secondary">No pull requests match the selected filters.</Typography>;
    }

    return (
        <Box>
            <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
                {selectedYear
                    ? 'Pull requests created each day.'
                    : 'Pull requests created, summed across ISO week-years by weekday and ISO week. ISO week 1 contains January 4.'}
            </Typography>
            <Box sx={{ overflowX: 'auto', mt: 1 }}>
                <Box component="table" aria-label="Pull request activity calendar" sx={{ borderSpacing: '3px', tableLayout: 'fixed' }}>
                    <thead>
                        <tr>
                            <th scope="col" />
                            {weeks.map((_, week) => {
                                const weekDate = selectedYear
                                    ? new Date(Date.UTC(Number(selectedYear), 0, 1 + week * 7 - startDay)).toISOString().slice(0, 10)
                                    : undefined;
                                const isoWeek = weekDate ? getIsoWeek(weekDate) : undefined;
                                const weekLabel = isoWeek ? `ISO week ${isoWeek.week}, ${isoWeek.year}` : `ISO week ${week + 1}`;
                                return (
                                    <Box component="th" scope="col" key={week} aria-label={weekLabel} title={weekLabel}
                                        sx={{ position: 'relative', height: 20, minWidth: 12, textAlign: 'left', fontSize: 11, fontWeight: 'normal', color: 'text.secondary' }}>
                                        <Box component="span" sx={{ position: 'absolute', bottom: 0, left: 0, whiteSpace: 'nowrap' }}>
                                            {selectedYear ? monthLabels.find(month => month.week === week)?.name : (week % 4 === 0 ? week + 1 : '')}
                                        </Box>
                                    </Box>
                                );
                            })}
                        </tr>
                    </thead>
                    <tbody>
                        {DAY_NAMES.map((day, dayIndex) => (
                            <tr key={day}>
                                <Box component="th" scope="row" sx={{ p: 0, pr: 1, fontSize: 11, lineHeight: '12px', fontWeight: 'normal', color: 'text.secondary', textAlign: 'right' }}>
                                    {dayIndex % 2 === 0 ? day.slice(0, 3) : ''}
                                    <Box component="span" sx={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0, 0, 0, 0)' }}>{day}</Box>
                                </Box>
                                {weeks.map((week, weekIndex) => {
                                    const cell = week[dayIndex];
                                    const level = cell.count === 0 ? 0 : Math.min(4, Math.ceil(cell.count / maxCount * 4));
                                    const label = cell.dates.length === 0
                                        ? 'No date in this period'
                                        : selectedYear
                                            ? `${cell.dates[0]}: ${cell.count} pull requests`
                                            : `ISO week ${weekIndex + 1}, ${day}: ${cell.count} pull requests across ${cell.dates.length} ISO week-years`;
                                    return (
                                        <Box component="td" key={weekIndex} title={label} aria-label={label}
                                            sx={{ width: 12, minWidth: 12, height: 12, p: 0, borderRadius: '2px',
                                                backgroundColor: cell.dates.length ? colors[level] : 'transparent' }} />
                                    );
                                })}
                            </tr>
                        ))}
                    </tbody>
                </Box>
            </Box>
            <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'flex-end', gap: 0.5, mt: 1 }}>
                <Typography variant="caption" color="text.secondary">Less</Typography>
                {colors.map(color => <Box key={color} sx={{ width: 12, height: 12, borderRadius: '2px', backgroundColor: color }} />)}
                <Typography variant="caption" color="text.secondary">More</Typography>
            </Box>
        </Box>
    );
}

export default ActivityCalendar;
