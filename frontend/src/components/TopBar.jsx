import React from 'react';
import { Link } from 'react-router-dom';
import { Settings, FolderKanban, Star, Newspaper } from 'lucide-react';
import { withBase, isEmbedMode } from '../lib/base';

// The sticky top bar of the pages in the `.pa` look (home.css). Extra nav items go in as children.
const TopBar = ({ children }) => {
    const embed = isEmbedMode();
    return (
        <div className="pa-top">
            <div className="in">
                {!embed && <Link to="/" className="pa-brand">Paper Agent</Link>}
                <nav className="pa-nav">
                    {embed && <Link to="/"><Newspaper size={14} />Digest</Link>}
                    <a href={withBase('/picks')}><Star size={14} />Picks</a>
                    <Link to="/projects"><FolderKanban size={14} />Projects</Link>
                    <Link to="/settings"><Settings size={14} />Settings</Link>
                    {children}
                </nav>
            </div>
        </div>
    );
};

export default TopBar;
