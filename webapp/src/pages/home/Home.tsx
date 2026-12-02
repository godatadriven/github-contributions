import { ApexChartEventOpts, ApexOptions } from 'apexcharts';
import { Counter, OrderedCounter, PullRequestCounter, StackedOrderedCounter } from '../../types/global.ts';
import { Grid, Typography, useTheme } from '@mui/material';
import { QueryFilter, useQueryFilter } from '../../hooks/useQueryFilter.ts';
import { runQuery, useDuckDb } from 'duckdb-wasm-kit';
import { useCallback, useEffect, useMemo, useState } from 'react';

import ActivityCalendar from './ActivityCalendar.tsx';
import { DailyPullRequests } from './activityCalendar.ts';
import PlaceholderCard from '../../components/PlaceHolderCard.tsx';
import ReactApexChart from 'react-apexcharts';
import SelectBox from '../../components/SelectBox.tsx';
import Slider from '../../components/Slider.tsx';
import debounce from 'lodash/debounce';
import { format } from 'date-fns';
import useQuery from '../../hooks/useQuery.ts';

interface RepositoryRow {
    owner: string;
    name: string;
}

function isRepositoryRow(value: unknown): value is RepositoryRow {
    if (typeof value !== 'object' || value === null) {
        return false;
    }

    const candidate = value as Record<string, unknown>;
    return typeof candidate.owner === 'string' && typeof candidate.name === 'string';
}

function getCategoryLabels(config?: ApexChartEventOpts): string[] | undefined {
    const globals = config?.w.globals as unknown;
    if (typeof globals !== 'object' || globals === null) {
        return undefined;
    }

    const categoryLabels = (globals as { categoryLabels?: unknown }).categoryLabels;
    if (!Array.isArray(categoryLabels) || !categoryLabels.every((label) => typeof label === 'string')) {
        return undefined;
    }

    return categoryLabels;
}

const STAR_OPTIONS = [0, 2, 10, 20, 50, 100, 250, 500, 1000, 2000, 5000, 10000];
const DEFAULT_STAR_INDEX = 1;

function Home() {
    const { db } = useDuckDb();
    const theme = useTheme();
    const defaultSelection = 'All';
    const [authorFilter, setAuthorFilter] = useState<QueryFilter>();
    const [organizationFilter, setOrganizationFilter] = useState<QueryFilter>();
    const [repositoryFilter, setRepositoryFilter] = useState<QueryFilter>();
    const [ownerFilter, setOwnerFilter] = useState<QueryFilter>();
    const [starsSliderIndex, setStarsSliderIndex] = useState<number>(DEFAULT_STAR_INDEX);
    const [starsFilter, setStarsFilter] = useState<QueryFilter>({
        column: 'rep.stargazers_count',
        operator: '>=',
        target: STAR_OPTIONS[DEFAULT_STAR_INDEX].toString()
    });
    const [organization, setOrganization] = useState(defaultSelection);
    const [author, setAuthor] = useState(defaultSelection);
    const [repositoryOwner, setRepositoryOwner] = useState(defaultSelection);
    const [repository, setRepository] = useState(defaultSelection);
    const [year, setYear] = useState(defaultSelection);
    const selectedYear = year !== defaultSelection ? year : undefined;
    const yearFilter = useMemo<QueryFilter | undefined>(
        () => selectedYear
            ? {
                column: 'EXTRACT(YEAR FROM CAST(pr.created_at AS DATE))',
                operator: '=',
                target: selectedYear,
            }
            : undefined,
        [selectedYear]
    );
    const filters = [authorFilter, organizationFilter, repositoryFilter, ownerFilter, yearFilter, starsFilter];
    const filterClause = useQueryFilter(filters);
    const primaryChartQuery = selectedYear
        ? `
        WITH week_starts AS (
            SELECT DATE_TRUNC('week', start_date) AS week_start
            FROM (
                WITH recursive weeks AS (
                    SELECT DATE '${selectedYear}-01-01' AS start_date,
                        LEAST(CURRENT_DATE, DATE '${selectedYear}-12-31') AS end_date
                    UNION ALL
                    SELECT start_date + INTERVAL '1 week',
                        end_date
                    FROM weeks
                    WHERE start_date < end_date
                )
                SELECT start_date
                FROM weeks
            )
        ),
        weekly_prs AS (
            SELECT DATE_TRUNC('week', CAST(pr.created_at AS DATE)) AS orderedField,
                   COUNT(DISTINCT CASE WHEN NOT COALESCE(pr.is_agent_assisted, FALSE) THEN pr.title END) AS artisanal,
                   COUNT(DISTINCT CASE WHEN COALESCE(pr.is_agent_assisted, FALSE) THEN pr.title END) AS aiAssisted
            FROM main_marts.fct_pull_requests pr
            LEFT JOIN main_marts.fct_repositories rep ON full_repository_name = rep.full_name
            ${filterClause}
            GROUP BY DATE_TRUNC('week', CAST(pr.created_at AS DATE))
        )
        SELECT week_starts.week_start AS orderedField,
               COALESCE(weekly_prs.artisanal, 0) AS artisanal,
               COALESCE(weekly_prs.aiAssisted, 0) AS aiAssisted
        FROM week_starts
        LEFT JOIN weekly_prs ON week_starts.week_start = weekly_prs.orderedField
        ORDER BY orderedField;
    `
        : `
        WITH quarterly_prs AS (
            SELECT DATE_TRUNC('quarter', CAST(pr.created_at AS DATE)) AS orderedField,
                   COUNT(DISTINCT CASE WHEN NOT COALESCE(pr.is_agent_assisted, FALSE) THEN pr.title END) AS artisanal,
                   COUNT(DISTINCT CASE WHEN COALESCE(pr.is_agent_assisted, FALSE) THEN pr.title END) AS aiAssisted
            FROM main_marts.fct_pull_requests pr
            LEFT JOIN main_marts.fct_repositories rep ON full_repository_name = rep.full_name
            ${filterClause}
            GROUP BY DATE_TRUNC('quarter', CAST(pr.created_at AS DATE))
        ),
        bounds AS (
            SELECT MIN(orderedField) AS min_quarter, MAX(orderedField) AS max_quarter
            FROM quarterly_prs
        ),
        quarter_starts AS (
            SELECT unnest(generate_series(min_quarter, max_quarter, INTERVAL '3 months')) AS quarter_start
            FROM bounds
            WHERE min_quarter IS NOT NULL AND max_quarter IS NOT NULL
        )
        SELECT quarter_starts.quarter_start AS orderedField,
               COALESCE(quarterly_prs.artisanal, 0) AS artisanal,
               COALESCE(quarterly_prs.aiAssisted, 0) AS aiAssisted
        FROM quarter_starts
        LEFT JOIN quarterly_prs ON quarter_starts.quarter_start = quarterly_prs.orderedField
        ORDER BY orderedField;
    `;
    const secondaryChartQuery = selectedYear
        ? `
        SELECT DATE_TRUNC('month', CAST(pr.created_at AS DATE)) AS orderedField,
               COUNT(DISTINCT CASE WHEN NOT COALESCE(pr.is_agent_assisted, FALSE) THEN pr.title END) AS artisanal,
               COUNT(DISTINCT CASE WHEN COALESCE(pr.is_agent_assisted, FALSE) THEN pr.title END) AS aiAssisted
        FROM main_marts.fct_pull_requests pr
        LEFT JOIN main_marts.fct_repositories rep ON full_repository_name = rep.full_name
        ${filterClause}
        GROUP BY DATE_TRUNC('month', CAST(pr.created_at AS DATE))
        ORDER BY orderedField;
    `
        : `
        WITH yearly_prs AS (
            SELECT DATE_TRUNC('year', CAST(pr.created_at AS DATE)) AS orderedField,
                   COUNT(DISTINCT CASE WHEN NOT COALESCE(pr.is_agent_assisted, FALSE) THEN pr.title END) AS artisanal,
                   COUNT(DISTINCT CASE WHEN COALESCE(pr.is_agent_assisted, FALSE) THEN pr.title END) AS aiAssisted
            FROM main_marts.fct_pull_requests pr
            LEFT JOIN main_marts.fct_repositories rep ON full_repository_name = rep.full_name
            ${filterClause}
            GROUP BY DATE_TRUNC('year', CAST(pr.created_at AS DATE))
        ),
        bounds AS (
            SELECT MIN(orderedField) AS min_year, MAX(orderedField) AS max_year
            FROM yearly_prs
        ),
        year_starts AS (
            SELECT unnest(generate_series(min_year, max_year, INTERVAL '1 year')) AS year_start
            FROM bounds
            WHERE min_year IS NOT NULL AND max_year IS NOT NULL
        )
        SELECT year_starts.year_start AS orderedField,
               COALESCE(yearly_prs.artisanal, 0) AS artisanal,
               COALESCE(yearly_prs.aiAssisted, 0) AS aiAssisted
        FROM year_starts
        LEFT JOIN yearly_prs ON year_starts.year_start = yearly_prs.orderedField
        ORDER BY orderedField;
    `;
    const organizationQuery = `SELECT distinct pr.author_organization AS organization FROM main_marts.fct_pull_requests pr LEFT JOIN main_marts.fct_repositories rep ON pr.full_repository_name = rep.full_name ${useQueryFilter([starsFilter])} ORDER BY lower(pr.author_organization);`;
    const authorQuery = `SELECT distinct pr.author FROM main_marts.fct_pull_requests pr LEFT JOIN main_marts.fct_repositories rep ON pr.full_repository_name = rep.full_name ${useQueryFilter([organizationFilter, starsFilter])} ORDER BY lower(pr.author);`;
    const ownerQuery = `SELECT distinct pr.owner FROM main_marts.fct_pull_requests pr LEFT JOIN main_marts.fct_repositories rep ON pr.full_repository_name = rep.full_name ${useQueryFilter([authorFilter, starsFilter])} ORDER BY lower(pr.owner);`;
    const repositoryQuery = `SELECT distinct pr.repository FROM main_marts.fct_pull_requests pr LEFT JOIN main_marts.fct_repositories rep ON pr.full_repository_name = rep.full_name ${useQueryFilter([authorFilter, ownerFilter, starsFilter])} ORDER BY lower(pr.repository)`;
    const yearQuery = `SELECT DISTINCT CAST(EXTRACT(YEAR FROM CAST(pr.created_at AS DATE)) AS VARCHAR) AS year FROM main_marts.fct_pull_requests pr LEFT JOIN main_marts.fct_repositories rep ON pr.full_repository_name = rep.full_name ${useQueryFilter([starsFilter])} ORDER BY year DESC;`;
    const pullRequestCountQuery = `SELECT count(*) as amount, count(*) FILTER (WHERE COALESCE(pr.is_agent_assisted, FALSE)) as aiAssisted FROM main_marts.fct_pull_requests pr LEFT JOIN main_marts.fct_repositories rep ON pr.full_repository_name = rep.full_name ${filterClause};`;
    const activityQuery = `SELECT CAST(CAST(pr.created_at AS DATE) AS VARCHAR) AS activityDate, count(*) AS amount FROM main_marts.fct_pull_requests pr LEFT JOIN main_marts.fct_repositories rep ON pr.full_repository_name = rep.full_name ${filterClause} GROUP BY CAST(pr.created_at AS DATE) ORDER BY activityDate;`;
    const repoCountQuery = `SELECT count(distinct repository) as amount FROM main_marts.fct_pull_requests pr LEFT JOIN main_marts.fct_repositories rep ON pr.full_repository_name = rep.full_name ${filterClause};`;
    const contributorCountQuery = `SELECT count(distinct author) as amount FROM main_marts.fct_pull_requests pr LEFT JOIN main_marts.fct_repositories rep ON pr.full_repository_name = rep.full_name ${filterClause};`;
    const pullRequestsPerRepoQuery = `SELECT repository AS orderedField, COUNT(DISTINCT title) AS amount FROM main_marts.fct_pull_requests pr LEFT JOIN main_marts.fct_repositories rep ON pr.full_repository_name = rep.full_name ${filterClause} GROUP BY repository ORDER BY amount DESC LIMIT 100;`;

    const { data: authors } = useQuery<{ author: string }>(authorQuery);
    const { data: organizations } = useQuery<{ organization: string }>(organizationQuery);
    const { data: repositories } = useQuery<{ repository: string }>(repositoryQuery);
    const { data: owners } = useQuery<{ owner: string }>(ownerQuery);
    const { data: years } = useQuery<{ year: string }>(yearQuery);
    const { data: pullRequestCount, loading: loadingPullRequests } = useQuery<PullRequestCounter>(pullRequestCountQuery);
    const { data: activity, loading: loadingActivity, error: activityError } = useQuery<DailyPullRequests>(activityQuery);
    const { data: repositoryCount, loading: loadingRepositories } = useQuery<Counter>(repoCountQuery);
    const { data: contributorCount, loading: loadingContributors } = useQuery<Counter>(contributorCountQuery);
    const { data: primaryChartCounts, loading: loadingPrimaryChart } = useQuery<StackedOrderedCounter<Date>>(primaryChartQuery);
    const { data: secondaryChartCounts, loading: loadingSecondaryChart } = useQuery<StackedOrderedCounter<Date>>(secondaryChartQuery);
    const { data: pullRequestsPerRepository, loading: loadingPerRepoData } = useQuery<OrderedCounter<string>>(pullRequestsPerRepoQuery);
    const allDataLoaded = Boolean(
        pullRequestCount &&
        repositoryCount &&
        contributorCount &&
        primaryChartCounts &&
        secondaryChartCounts &&
        pullRequestsPerRepository &&
        authors &&
        organizations &&
        repositories &&
        owners &&
        years
    );

    const preparedAuthors = useMemo<string[]>(() => {
        const prepData = authors ? authors.map(item => item.author) : [];
        if (author !== defaultSelection && !prepData.includes(author)) {
            prepData.unshift(author);
        }
        prepData.unshift(defaultSelection);
        return prepData;
    }, [authors, author]);

    const preparedOrganizations = useMemo<string[]>(() => {
        const prepData = organizations ? organizations.map(item => item.organization) : [];
        if (organization !== defaultSelection && !prepData.includes(organization)) {
            prepData.unshift(organization);
        }
        prepData.unshift(defaultSelection);
        return prepData;
    }, [organizations, organization]);

    const preparedRepositories = useMemo<string[]>(() => {
        const prepData = repositories ? repositories.map(item => item.repository) : [];
        if (repository !== defaultSelection && !prepData.includes(repository)) {
            prepData.unshift(repository);
        }
        prepData.unshift(defaultSelection);
        return prepData;
    }, [repositories, repository]);

    const preparedOwners = useMemo<string[]>(() => {
        const prepData = owners ? owners.map(item => item.owner) : [];
        if (repositoryOwner !== defaultSelection && !prepData.includes(repositoryOwner)) {
            prepData.unshift(repositoryOwner);
        }
        prepData.unshift(defaultSelection);
        return prepData;
    }, [owners, repositoryOwner]);

    const preparedYears = useMemo<string[]>(() => {
        const prepData = years ? years.map(item => item.year) : [];
        if (year !== defaultSelection && !prepData.includes(year)) {
            prepData.unshift(year);
        }
        prepData.unshift(defaultSelection);
        return prepData;
    }, [years, year]);

    const calculateValue = useCallback((value: number) => {
        return STAR_OPTIONS[value];
    }, []);

    const valueLabelFormat = (value: number) => {
        return `${value} ⭐+`;
    };

    const debouncedSetStarsFilter = useMemo(
        () => debounce((target: string) => {
            setStarsFilter({
                column: 'rep.stargazers_count',
                operator: '>=',
                target,
            });
        }, 500),
        []
    );

    useEffect(() => {
        return () => {
            debouncedSetStarsFilter.cancel();
        };
    }, [debouncedSetStarsFilter]);

    const onChangeStars = useCallback((_event: Event, newValue: number | number[]) => {
        const nextIndex = newValue as number;
        setStarsSliderIndex(nextIndex);
        debouncedSetStarsFilter(calculateValue(nextIndex).toString());
    }, [debouncedSetStarsFilter, calculateValue]);


    const chartOptions: ApexOptions = {
        chart: {
            type: 'bar',
        },
        colors: [theme.palette.primary.main],
        plotOptions: {
            bar: {
                borderRadius: 4,
                dataLabels: {
                    position: 'top',
                },
            }
        },
        dataLabels: {
            enabled: true,
            offsetY: -20,
            style: {
                fontSize: '10px',
                colors: [theme.palette.text.primary]
            }
        },
        xaxis: {
            position: 'top',
            axisTicks: {
                show: false
            },
            tooltip: {
                enabled: true,
            },
            labels: {
                show: false
            }
        },
        yaxis: {
            axisBorder: {
                show: true
            },
            axisTicks: {
                show: true,
                color: theme.palette.text.secondary,
            },
            labels: {
                show: true,
                style: {
                    colors: [theme.palette.text.primary]
                }
            }
        },
    };

    const stackedBarChartOptions: ApexOptions = {
        ...chartOptions,
        chart: {
            ...chartOptions.chart,
            stacked: true,
        },
        colors: [theme.palette.primary.main, theme.palette.secondary.main],
        plotOptions: {
            bar: {
                borderRadius: 4,
                dataLabels: {
                    total: {
                        enabled: true,
                        style: {
                            fontSize: '10px',
                            color: theme.palette.text.primary,
                        },
                    },
                },
            },
        },
        dataLabels: {
            enabled: false,
        },
        legend: {
            show: true,
            labels: {
                colors: theme.palette.text.primary,
            },
        },
    };

    const onClickTreemapEntry = useCallback((_: MouseEvent, __?: unknown, config?: ApexChartEventOpts) => {
        if (!db || author === defaultSelection) {
            return;
        }

        const dataPointIndex = config?.dataPointIndex;
        const categoryLabels = getCategoryLabels(config);
        const repo = typeof dataPointIndex === 'number' && Array.isArray(categoryLabels)
            ? categoryLabels[dataPointIndex]
            : undefined;

        if (!repo) {
            return;
        }

        void (async () => {
            const fullRepos = await runQuery(db, `SELECT owner, name FROM main_marts.fct_repositories WHERE name='${repo}';`);
            const fullJsonRepos = (fullRepos.toArray() as { toJSON: () => unknown }[])
                .map((row) => row.toJSON())
                .filter(isRepositoryRow);

            // in unique scenarios, such as with a lot of forks from one repository
            // there are cases when one author has PRs on multiple repo owners for the same repo name
            fullJsonRepos.forEach((fullRepo) => {
                const url = `https://github.com/${fullRepo.owner}/${fullRepo.name}/pulls?q=is:pr+author:${author}`;
                window.open(url, '_blank', 'noreferrer');
            });
        })();
    }, [author, db]);

    const onFilterChange = (
        value: string,
        setFilter: (filter: QueryFilter | undefined) => void,
        column: string,
        resetFilters?: ((filter: QueryFilter | undefined) => void)[],
        resetSelections?: ((selection: string) => void)[]
    ) => {
        if (value == defaultSelection) {
            setFilter(undefined);
        } else {
            setFilter({
                column,
                operator: '=',
                target: `'${value}'`
            });
        }
        resetFilters?.forEach((resetFilter) => resetFilter(undefined));
        resetSelections?.forEach((resetSelection) => resetSelection(defaultSelection));
    };

    useEffect(() => {
        onFilterChange(
            organization,
            setOrganizationFilter,
            'pr.author_organization',
            [setAuthorFilter, setOwnerFilter, setRepositoryFilter],
            [setAuthor, setRepositoryOwner, setRepository]
        );
    }, [organization]);

    useEffect(() => {
        onFilterChange(
            author,
            setAuthorFilter,
            'pr.author',
            [setOwnerFilter, setRepositoryFilter],
            [setRepositoryOwner, setRepository]
        );
    }, [author]);

    useEffect(() => {
        onFilterChange(
            repositoryOwner,
            setOwnerFilter,
            'pr.owner',
            [setRepositoryFilter],
            [setRepository]
        );
    }, [repositoryOwner]);

    useEffect(() => {
        onFilterChange(repository, setRepositoryFilter, 'pr.repository');
    }, [repository]);

    return (
        <Grid container spacing={2}>
            {allDataLoaded && (
                <>
                    <Grid size={{ xs: 12, sm: 6, md: 2 }}>
                        <SelectBox
                            label="Organization"
                            value={organization}
                            items={preparedOrganizations}
                            onChangeValue={setOrganization}
                        />
                    </Grid>
                    <Grid size={{ xs: 12, sm: 6, md: 2 }}>
                        <SelectBox
                            label="Author"
                            value={author}
                            items={preparedAuthors}
                            onChangeValue={setAuthor}
                        />
                    </Grid>
                    <Grid size={{ xs: 12, sm: 6, md: 2 }}>
                        <SelectBox
                            label="Repository owner"
                            value={repositoryOwner}
                            items={preparedOwners}
                            onChangeValue={setRepositoryOwner}
                        />
                    </Grid>
                    <Grid size={{ xs: 12, sm: 6, md: 2 }}>
                        <SelectBox
                            label="Repository"
                            value={repository}
                            items={preparedRepositories}
                            onChangeValue={setRepository}
                        />
                    </Grid>
                    <Grid size={{ xs: 12, sm: 6, md: 2 }}>
                        <SelectBox
                            label="Year"
                            value={year}
                            items={preparedYears}
                            onChangeValue={setYear}
                        />
                    </Grid>
                    <Grid size={{ xs: 12, sm: 6, md: 2 }}>
                        <Slider
                            label="Minimum Stars"
                            sliderProps={{
                                max: STAR_OPTIONS.length - 1,
                                value: starsSliderIndex,
                                step: 1,
                                min: 0,
                                size: 'small',
                                valueLabelDisplay: 'auto',
                                onChange: onChangeStars,
                                scale: calculateValue,
                                valueLabelFormat: valueLabelFormat,
                            }}
                        />
                    </Grid>
                    <Grid size={{ xs: 12, sm: 6, md: 4 }}>
                        <PlaceholderCard title="Total PRs" loading={loadingPullRequests}>
                            <Typography variant="h4">{pullRequestCount?.[0].amount}</Typography>
                            <Typography variant="caption" color="text.secondary">
                                AI Assisted: {pullRequestCount?.[0].aiAssisted ?? 0}
                            </Typography>
                        </PlaceholderCard>
                    </Grid>
                    <Grid size={{ xs: 12, sm: 6, md: 4 }}>
                        <PlaceholderCard title="Total Repositories" loading={loadingRepositories}>
                            <Typography variant="h4">{repositoryCount?.[0].amount}</Typography>
                        </PlaceholderCard>
                    </Grid>
                    <Grid size={{ xs: 12, sm: 6, md: 4 }}>
                        <PlaceholderCard title="Total Contributors" loading={loadingContributors}>
                            <Typography variant="h4">{contributorCount?.[0].amount}</Typography>
                        </PlaceholderCard>
                    </Grid>
                    <Grid size={{ xs: 12 }}>
                        <PlaceholderCard title={selectedYear ? `Pull request activity (${selectedYear})` : 'Pull request activity (all years)'} loading={loadingActivity}>
                            {activityError
                                ? <Typography color="error">Unable to load pull request activity.</Typography>
                                : activity && <ActivityCalendar data={activity} selectedYear={selectedYear} />}
                        </PlaceholderCard>
                    </Grid>
                    <Grid size={{ xs: 12, sm: 6, md: 6 }}>
                        <PlaceholderCard
                            title={selectedYear ? `Pull requests per week (${selectedYear})` : 'Pull requests per quarter (all time)'}
                            loading={loadingPrimaryChart}
                        >
                            <ReactApexChart
                                options={{
                                    ...stackedBarChartOptions,
                                    xaxis: {
                                        ...stackedBarChartOptions.xaxis,
                                        categories: primaryChartCounts?.map(item => format(
                                            item.orderedField,
                                            selectedYear ? 'dd-MM-yyyy (\'week\' II)' : 'QQQ yyyy'
                                        )),
                                    }
                                }}
                                series={[
                                    {
                                        name: 'Artisanal',
                                        data: primaryChartCounts?.map(item => item.artisanal) ?? [],
                                        type: 'bar'
                                    },
                                    {
                                        name: 'AI Assisted',
                                        data: primaryChartCounts?.map(item => item.aiAssisted) ?? [],
                                        type: 'bar'
                                    }
                                ]}
                                type="bar"
                            />
                        </PlaceholderCard>
                    </Grid>
                    <Grid size={{ xs: 12, sm: 6, md: 6 }}>
                        <PlaceholderCard
                            title={selectedYear ? `Pull requests per month (${selectedYear})` : 'Pull requests per year (all time)'}
                            loading={loadingSecondaryChart}
                        >
                            <ReactApexChart
                                options={{
                                    ...stackedBarChartOptions,
                                    xaxis: {
                                        ...stackedBarChartOptions.xaxis,
                                        categories: secondaryChartCounts?.map(item => format(
                                            item.orderedField,
                                            selectedYear ? 'MMMM yyyy' : 'yyyy'
                                        )),
                                    }
                                }}
                                series={[
                                    {
                                        name: 'Artisanal',
                                        data: secondaryChartCounts?.map(item => item.artisanal) ?? [],
                                        type: 'bar'
                                    },
                                    {
                                        name: 'AI Assisted',
                                        data: secondaryChartCounts?.map(item => item.aiAssisted) ?? [],
                                        type: 'bar'
                                    }
                                ]}
                                type="bar"
                            />
                        </PlaceholderCard>
                    </Grid>
                    <Grid size={{ xs: 12, sm: 12, md: 12 }}>
                        <PlaceholderCard title="Top 100 Contributed Repositories" loading={loadingPerRepoData}>
                            <ReactApexChart
                                options={{
                                    ...chartOptions,
                                    chart: {
                                        ...chartOptions.chart,
                                        type: 'treemap',
                                        events: {
                                            click: onClickTreemapEntry
                                        }
                                    },
                                }}
                                series={[{
                                    data: pullRequestsPerRepository?.map(item => ({
                                        x: item.orderedField,
                                        y: item.amount
                                    })) ?? [],
                                }]}
                                type="treemap"
                            />
                        </PlaceholderCard>
                    </Grid>
                </>
            )}
        </Grid>
    );

}

export default Home;
